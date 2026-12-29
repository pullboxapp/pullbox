"""Bounded canonical targets for an explicitly requested story-arc search."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import Exists, exists, func, select

from pullbox.models.issue import Issue
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcLifecycle,
    StoryArcResolutionState,
)
from pullbox.services.search_targets import (
    IssueSearchTarget,
    missing_issue_filter,
    search_target_statement,
    search_targets_from_rows,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession


async def story_arc_search_ceiling(session: AsyncSession, story_arc_id: int) -> int:
    """Freeze a finite issue-ID ceiling without materializing the arc catalog."""
    result = await session.scalar(
        select(func.max(IssueStoryArc.issue_id)).where(IssueStoryArc.story_arc_id == story_arc_id)
    )
    return int(result or 0)


async def load_story_arc_search_eligible_counts(
    session: AsyncSession,
    story_arc_ids: Sequence[int],
) -> dict[int, int]:
    """Count currently searchable missing issues for bounded registry rows."""
    if not story_arc_ids:
        return {}
    if len(story_arc_ids) > 100:
        raise ValueError("Story Arc search eligibility is limited to 100 visible arcs")
    result = await session.execute(
        select(IssueStoryArc.story_arc_id, func.count(func.distinct(Issue.id)))
        .join(StoryArc, StoryArc.id == IssueStoryArc.story_arc_id)
        .join(Issue, Issue.id == IssueStoryArc.issue_id)
        .where(
            IssueStoryArc.story_arc_id.in_(story_arc_ids),
            IssueStoryArc.resolution_state == StoryArcResolutionState.RESOLVED,
            StoryArc.lifecycle == StoryArcLifecycle.ACTIVE,
            missing_issue_filter(manual=True),
        )
        .group_by(IssueStoryArc.story_arc_id)
    )
    return {int(story_arc_id): int(count) for story_arc_id, count in result.all()}


def _membership(story_arc_id: int) -> Exists:
    return exists().where(
        IssueStoryArc.story_arc_id == story_arc_id,
        IssueStoryArc.issue_id == Issue.id,
        IssueStoryArc.resolution_state == StoryArcResolutionState.RESOLVED,
        StoryArc.id == IssueStoryArc.story_arc_id,
        StoryArc.lifecycle == StoryArcLifecycle.ACTIVE,
    )


async def arc_target_still_eligible(
    session: AsyncSession,
    story_arc_id: int,
    series_id: int,
    issue_id: int,
    *,
    manual: bool = False,
    search_log_id: int | None = None,
) -> bool:
    """Recheck at handoff without rebuilding a provider query plan."""
    return (
        await session.scalar(
            select(Issue.id).where(
                Issue.id == issue_id,
                Issue.series_id == series_id,
                missing_issue_filter(manual=manual, search_log_id=search_log_id),
                _membership(story_arc_id),
            )
        )
        is not None
    )


async def load_story_arc_missing_search_targets(
    session: AsyncSession,
    story_arc_id: int,
    *,
    issue_ids: Sequence[int] | None = None,
    series_id: int | None = None,
    after_issue_id: int = 0,
    ceiling_issue_id: int | None = None,
    limit: int = 100,
    manual: bool = False,
) -> list[IssueSearchTarget]:
    """Search only resolved, missing arc members while preserving explicit skips.

    Manual arc searches need not enable whole-series or arc monitoring. They
    still respect existing files, active downloads,
    unresolved memberships, and pending intervention decisions.
    """
    if not 1 <= limit <= 100 or after_issue_id < 0:
        raise ValueError("Story Arc search pages require a limit of 1-100 and a valid cursor")
    if issue_ids is not None and (not issue_ids or len(issue_ids) > 100):
        if not issue_ids:
            return []
        raise ValueError("Story Arc search ID batches must not exceed 100")
    statement = (
        search_target_statement()
        .where(
            Issue.id > after_issue_id,
            missing_issue_filter(manual=manual),
            _membership(story_arc_id),
        )
        .order_by(Issue.id)
        .limit(limit)
    )
    if issue_ids is not None:
        statement = statement.where(Issue.id.in_(issue_ids))
    if series_id is not None:
        statement = statement.where(Issue.series_id == series_id)
    if ceiling_issue_id is not None:
        statement = statement.where(Issue.id <= ceiling_issue_id)
    return await search_targets_from_rows(session, (await session.execute(statement)).all())
