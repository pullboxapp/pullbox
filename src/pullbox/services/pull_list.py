"""Pull List issue accounting and guarded series monitoring."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import and_, case, func, or_, select, update

from pullbox.core.operation_logging import committed_event
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.series import Series
from pullbox.services.issue_acquisition import (
    acquiring,
    available_for_monitoring,
    pending_review,
    registered_file,
)
from pullbox.services.search_targets import automatic_search_release_filter, monitored_arc_member

if TYPE_CHECKING:
    from datetime import date

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.selectable import Subquery

logger = structlog.get_logger(__name__)


def issue_flags(series_ids: set[int] | None = None, *, today: date | None = None) -> Subquery:
    """Share eligibility between library totals and the current page's action links."""
    # Without materialization SQLite repeats the same probes for each aggregate.
    stmt = select(
        Issue.id,
        Issue.series_id,
        Issue.status,
        Issue.manual_skip,
        registered_file().label("owned"),
        acquiring().label("active"),
        pending_review().label("pending"),
        monitored_arc_member().label("arc"),
        automatic_search_release_filter(today=today).label("due"),
    )
    if series_ids is not None:
        stmt = stmt.where(Issue.series_id.in_(series_ids))
    facts = stmt.cte("issue_facts").prefix_with("MATERIALIZED", dialect="sqlite")
    c = facts.c
    missing = and_(~c.owned, ~c.active)
    available = and_(missing, ~c.manual_skip)
    wanted = and_(available, c.status == IssueStatus.WANTED)
    searchable = and_(wanted, ~c.pending)
    review = and_(
        missing,
        or_(
            c.pending,
            c.status.in_((IssueStatus.OWNED, IssueStatus.DOWNLOADING, IssueStatus.UNKNOWN)),
        ),
    )
    arc = and_(available, c.arc, c.status.in_((IssueStatus.SKIPPED, IssueStatus.WANTED)))
    return select(
        c.id,
        c.series_id,
        c.owned,
        c.active,
        c.due,
        wanted.label("wanted"),
        searchable.label("searchable"),
        review.label("review"),
        arc.label("arc"),
    ).subquery()


def issue_counts() -> Subquery:
    """Count each issue once, even if several copies, transfers or arcs reference it."""
    c = issue_flags().c
    return (
        select(
            c.series_id,
            func.count().label("total_issues"),
            func.sum(case((c.owned, 1), else_=0)).label("owned_count"),
            func.sum(case((c.active, 1), else_=0)).label("downloading_count"),
            func.sum(case((c.wanted, 1), else_=0)).label("wanted_count"),
            func.sum(case((c.searchable, 1), else_=0)).label("searchable_count"),
            func.sum(case((c.searchable & c.due, 1), else_=0)).label("due_count"),
            func.sum(case((c.review, 1), else_=0)).label("review_count"),
            func.sum(case((c.arc, 1), else_=0)).label("arc_count"),
            func.sum(case((c.arc & c.review, 1), else_=0)).label("review_arc_count"),
        )
        .group_by(c.series_id)
        .subquery()
    )


class ResumeChangedError(Exception):
    """The selection or its search eligibility changed after confirmation."""


@dataclass(frozen=True, slots=True)
class ResumeImpact:
    new_ids: frozenset[int]
    due: int
    pending: int
    future: int
    token: str

    @property
    def new_wanted(self) -> int:
        return len(self.new_ids)


async def resume_impact(session: AsyncSession, series_id: int) -> ResumeImpact:
    """Include existing Wanted rows in search impact, not in the transition count."""
    rows = await session.execute(
        select(Issue.id, Issue.status, pending_review(), automatic_search_release_filter())
        .where(
            Issue.series_id == series_id,
            Issue.status.in_((IssueStatus.SKIPPED, IssueStatus.WANTED)),
            available_for_monitoring(),
        )
        .order_by(Issue.id)
    )
    new_ids: set[int] = set()
    due = pending = future = 0
    digest = hashlib.sha256(f"resume:{series_id}".encode())
    for issue_id, status, held, ready in rows:
        digest.update(f"|{issue_id}:{status.value}:{int(held)}:{int(ready)}".encode())
        if status == IssueStatus.SKIPPED:
            new_ids.add(issue_id)
        if held:
            pending += 1
        elif ready:
            due += 1
        else:
            future += 1
    return ResumeImpact(frozenset(new_ids), due, pending, future, digest.hexdigest())


async def confirm_resume(
    session: AsyncSession, series_id: int, token: str
) -> list[tuple[int, int]]:
    """Serialize on the series, then verify the exact preview inside the write transaction."""
    from pullbox.services.series_service import want_auto_skipped_issues

    if not token:
        raise ResumeChangedError
    changed = await session.scalar(
        update(Series)
        .where(Series.id == series_id, Series.monitored.is_(False))
        .values(monitored=True)
        .returning(Series.id)
    )
    if changed is None:
        raise ResumeChangedError
    impact = await resume_impact(session, series_id)
    if impact.token != token:
        raise ResumeChangedError
    wanted = await want_auto_skipped_issues(session, [series_id])
    if impact.new_ids != {issue_id for issue_id, _ in wanted}:
        raise ResumeChangedError
    committed_event(
        session,
        logger,
        "series_monitoring_toggled",
        series_id=series_id,
        monitored=True,
        new_wanted=impact.new_wanted,
        eligible_now=impact.due,
        upcoming=impact.future,
        pending_review=impact.pending,
    )
    return wanted
