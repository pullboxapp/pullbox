"""Page-scoped Pull List destinations, without starting searches or resolving watches."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy import and_, exists, or_, select

from pullbox.models.issue import Issue
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.models.story_arc import IssueStoryArc, StoryArc
from pullbox.services.pull_list import issue_flags
from pullbox.services.search_targets import monitored_arc_chapter
from pullbox.ui.formatters import format_issue_number
from pullbox.ui.intervention_filter_helpers import intervention_lane_clause

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(slots=True)
class SeriesAttention:
    issues: dict[int, str] = field(default_factory=dict)
    matches: set[int] = field(default_factory=set)
    recoveries: set[int] = field(default_factory=set)
    checks: set[int] = field(default_factory=set)
    arcs: dict[int, str] = field(default_factory=dict)


async def load_attention(session: AsyncSession, series_ids: set[int]) -> dict[int, SeriesAttention]:
    """One query for visible exceptions. Multiple releases and arcs may share an issue."""
    if not series_ids:
        return {}
    flags = issue_flags(series_ids)
    c = flags.c
    pending = (
        exists()
        .where(PendingMatch.issue_id == c.id, PendingMatch.status == PendingMatchStatus.PENDING)
        .correlate(flags)
    )
    arcs = (
        select(IssueStoryArc.issue_id, StoryArc.id, StoryArc.name)
        .select_from(IssueStoryArc)
        .join(StoryArc, monitored_arc_chapter())
        .subquery()
    )
    rows = await session.execute(
        select(
            c.series_id,
            c.id,
            Issue.issue_number,
            Issue.issue_number_text,
            c.review,
            pending.where(intervention_lane_clause("review")).label("in_queue"),
            pending.where(intervention_lane_clause("recovery")).label("in_recovery"),
            arcs.c.id.label("arc_id"),
            arcs.c.name,
        )
        .select_from(flags)
        .join(Issue, Issue.id == c.id)
        .outerjoin(arcs, and_(c.arc, arcs.c.issue_id == c.id))
        .where(or_(c.review, c.arc))
        .order_by(c.series_id, Issue.issue_number, c.id, arcs.c.name, arcs.c.id)
    )
    result: dict[int, SeriesAttention] = defaultdict(SeriesAttention)
    for row in rows:
        item = result[row.series_id]
        item.issues[row.id] = format_issue_number(row.issue_number, row.issue_number_text)
        if row.arc_id is not None:
            item.arcs[row.arc_id] = row.name
        if row.review:
            if row.in_queue:
                item.matches.add(row.id)
            if row.in_recovery:
                item.recoveries.add(row.id)
            if not (row.in_queue or row.in_recovery):
                item.checks.add(row.id)
    return result
