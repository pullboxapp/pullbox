"""Shared, read-only Story Arc evidence for registry, detail and file status refreshes."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import case, func, select, true

from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcLifecycle,
    StoryArcPlacement,
    StoryArcPlacementState,
    StoryArcResolutionState,
)
from pullbox.models.story_arc_sync import StoryArcSyncWork, StoryArcSyncWorkState
from pullbox.services.detail_acquisition import detail_facts
from pullbox.services.story_arc_membership_policy import (
    missing_chapter_filter,
    order_review_filter,
    resolved_chapter_filter,
)
from pullbox.services.story_arc_sync_queue import current_story_arc_sync_conditions

if TYPE_CHECKING:
    from sqlalchemy.sql import Select
    from sqlalchemy.sql.elements import ColumnElement
    from sqlalchemy.sql.selectable import Subquery


def current_story_arc_sync_work_ids(
    story_arc_id: int | None = None, *, include_imports: bool = False
) -> Select[int]:
    # Old revisions and source generations are history, not new user decisions.
    return (
        select(func.max(StoryArcSyncWork.id))
        .join(IssueStoryArc, IssueStoryArc.id == StoryArcSyncWork.issue_story_arc_id)
        .join(StoryArc, StoryArc.id == IssueStoryArc.story_arc_id)
        .join(LibraryFile, LibraryFile.id == StoryArcSyncWork.library_file_id)
        .where(
            StoryArc.id == story_arc_id if story_arc_id is not None else true(),
            LibraryFile.issue_id == IssueStoryArc.issue_id,
            true() if include_imports else IssueStoryArc.sync_eligible.is_(True),
            IssueStoryArc.resolution_state == StoryArcResolutionState.RESOLVED,
            true() if include_imports else StoryArcSyncWork.origin_import_job_id.is_(None),
            true() if include_imports else StoryArcSyncWork.claimable.is_(True),
            current_story_arc_sync_conditions(),
        )
        .group_by(StoryArcSyncWork.issue_story_arc_id, StoryArcSyncWork.library_file_id)
    )


def separate_placement_review(arc_id: int | None = None) -> ColumnElement[bool]:
    """Count the same chapter and failure once, even when both records report it."""
    return (
        ~select(StoryArcSyncWork.id)
        .where(
            StoryArcSyncWork.issue_story_arc_id == StoryArcPlacement.issue_story_arc_id,
            StoryArcSyncWork.id.in_(current_story_arc_sync_work_ids(arc_id, include_imports=True)),
            StoryArcSyncWork.state == StoryArcSyncWorkState.FAILED,
            StoryArcSyncWork.last_error_code
            == StoryArcPlacement.last_result["error_code"].as_string(),
        )
        .correlate(StoryArcPlacement)
        .exists()
    )


def _placement_problem_counts_subquery(arc_id: int | None) -> Subquery:
    return (
        select(
            IssueStoryArc.story_arc_id.label("story_arc_id"),
            func.count(StoryArcPlacement.id).label("placement_problem_count"),
        )
        .join(StoryArcPlacement, StoryArcPlacement.issue_story_arc_id == IssueStoryArc.id)
        .where(
            IssueStoryArc.story_arc_id == arc_id if arc_id is not None else true(),
            separate_placement_review(arc_id),
            StoryArcPlacement.state.in_(
                (
                    StoryArcPlacementState.MISSING,
                    StoryArcPlacementState.DRIFTED,
                    StoryArcPlacementState.FAILED,
                )
            ),
        )
        .group_by(IssueStoryArc.story_arc_id)
        .subquery()
    )


def _sync_failure_counts_subquery(arc_id: int | None) -> Subquery:
    return (
        select(
            IssueStoryArc.story_arc_id.label("story_arc_id"),
            func.count(func.distinct(StoryArcSyncWork.issue_story_arc_id)).label(
                "sync_failure_count"
            ),
        )
        .join(StoryArcSyncWork, StoryArcSyncWork.issue_story_arc_id == IssueStoryArc.id)
        .where(
            StoryArcSyncWork.state == StoryArcSyncWorkState.FAILED,
            StoryArcSyncWork.id.in_(current_story_arc_sync_work_ids(arc_id, include_imports=True)),
        )
        .group_by(IssueStoryArc.story_arc_id)
        .subquery()
    )


def pending_chapter_review() -> ColumnElement[bool]:
    return (IssueStoryArc.resolution_state == StoryArcResolutionState.PENDING) | (
        resolved_chapter_filter() & order_review_filter()
    )


def arc_counts(arc_id: int | None = None) -> Subquery:
    """Count chapter slots, distinct issue decisions and current file exceptions separately."""
    scope = IssueStoryArc.story_arc_id == arc_id if arc_id is not None else true()
    linked = select(IssueStoryArc.issue_id).where(scope, resolved_chapter_filter())
    facts = detail_facts(Issue.id.in_(linked))
    resolved = resolved_chapter_filter()
    m = (
        select(
            IssueStoryArc.story_arc_id,
            func.count().label("membership_count"),
            func.count().filter(resolved).label("resolved_count"),
            func.count().filter(resolved & facts.c.owned).label("owned_count"),
            func.count().filter(pending_chapter_review()).label("pending_count"),
            func.count().filter(missing_chapter_filter()).label("missing_count"),
            func.count()
            .filter(IssueStoryArc.resolution_state == StoryArcResolutionState.AMBIGUOUS)
            .label("ambiguous_count"),
            func.count()
            .filter(IssueStoryArc.resolution_state == StoryArcResolutionState.CONFLICT)
            .label("conflict_count"),
            func.count(func.distinct(IssueStoryArc.issue_id))
            .filter(resolved & facts.c.review)
            .label("acquisition_review_count"),
        )
        .outerjoin(facts, facts.c.id == IssueStoryArc.issue_id)
        .where(scope)
        .group_by(IssueStoryArc.story_arc_id)
        .subquery()
    )
    placements = _placement_problem_counts_subquery(arc_id)
    sync = _sync_failure_counts_subquery(arc_id)
    active = StoryArc.lifecycle == StoryArcLifecycle.ACTIVE
    # Retain archived membership history without counting it as actionable work.
    chapters = case(
        (
            active,
            func.coalesce(
                m.c.pending_count + m.c.missing_count + m.c.ambiguous_count + m.c.conflict_count, 0
            ),
        ),
        else_=0,
    )
    acquisitions = case((active, func.coalesce(m.c.acquisition_review_count, 0)), else_=0)
    files = case(
        (
            active,
            func.coalesce(placements.c.placement_problem_count, 0)
            + func.coalesce(sync.c.sync_failure_count, 0),
        ),
        else_=0,
    )
    return (
        select(
            StoryArc.id.label("story_arc_id"),
            func.coalesce(m.c.membership_count, 0).label("membership_count"),
            func.coalesce(m.c.resolved_count, 0).label("resolved_count"),
            func.coalesce(m.c.owned_count, 0).label("owned_count"),
            func.coalesce(m.c.pending_count, 0).label("pending_count"),
            func.coalesce(m.c.missing_count, 0).label("missing_count"),
            func.coalesce(m.c.ambiguous_count, 0).label("ambiguous_count"),
            func.coalesce(m.c.conflict_count, 0).label("conflict_count"),
            func.coalesce(placements.c.placement_problem_count, 0).label("placement_problem_count"),
            func.coalesce(sync.c.sync_failure_count, 0).label("sync_failure_count"),
            chapters.label("chapter_review_count"),
            acquisitions.label("acquisition_review_count"),
            files.label("file_review_count"),
            (chapters + acquisitions + files).label("review_count"),
        )
        .select_from(StoryArc)
        .outerjoin(m, m.c.story_arc_id == StoryArc.id)
        .outerjoin(placements, placements.c.story_arc_id == StoryArc.id)
        .outerjoin(sync, sync.c.story_arc_id == StoryArc.id)
        .where(StoryArc.id == arc_id if arc_id is not None else true())
        .subquery()
    )
