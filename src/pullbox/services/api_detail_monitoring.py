"""Review individual acquisition intent and the independent demand from Story Arcs."""

from datetime import UTC, datetime

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError, PullboxError
from pullbox.core.operation_logging import committed_event
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.series import Series
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcLifecycle,
    StoryArcResolutionState,
)
from pullbox.schemas.api_monitoring import (
    ArcMonitoringPreview,
    ArcMonitoringResult,
    ConfirmIssueIntent,
    ConfirmMonitoring,
    IssueIntent,
    IssueIntentPreview,
    IssueIntentResult,
)
from pullbox.services.api_monitoring import monitoring_proof, reserve_writer
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.detail_acquisition import detail_state, set_monitoring
from pullbox.services.issue_acquisition import available_for_monitoring, pending_review
from pullbox.services.search_targets import (
    automatic_search_release_filter,
    monitored_arc_chapter,
    wanted_issue_eligibility_filter,
)
from pullbox.services.story_arc_service import StoryArcService, StoryArcServiceError

logger = structlog.get_logger(__name__)


def _conflict() -> PullboxError:
    return PullboxError(
        "The monitoring decision no longer applies. Review the current status.",
        "MONITORING_CHANGED",
        409,
    )


async def _issue_plan(
    db: AsyncSession,
    key: ApiPrincipal,
    issue_id: int,
    body: IssueIntent,
    confirmation: str | None = None,
) -> tuple[Issue, IssueIntentPreview]:
    query = (
        select(
            Issue,
            Series.title,
            Series.monitored,
            automatic_search_release_filter(),
            wanted_issue_eligibility_filter(),
        )
        .join(Series, Series.id == Issue.series_id)
        .where(Issue.id == issue_id)
    )
    if confirmation is not None:
        await reserve_writer(db)
        query = query.with_for_update()
    row = (await db.execute(query)).one_or_none()
    if row is None:
        raise NotFoundError("Issue", issue_id)
    issue, series_title, monitored, released, eligible = row
    current = await detail_state(db, issue_id)
    wanted = body.status == "wanted"
    if not current.can_monitor:
        raise PullboxError(
            "Verify the library file and download state before changing this issue.",
            "ISSUE_UNAVAILABLE",
            409,
        )
    # An automatic Skip is not a manual veto, even when both labels say Skipped.
    if issue.status.value == body.status and issue.manual_skip == (not wanted):
        raise _conflict()
    arcs = list(
        await db.scalars(
            select(StoryArc.id)
            .join(IssueStoryArc, IssueStoryArc.story_arc_id == StoryArc.id)
            .where(IssueStoryArc.issue_id == issue_id, monitored_arc_chapter())
            .order_by(StoryArc.id)
        )
    )
    proof = monitoring_proof(
        key,
        "issue",
        confirmation,
        issue_id=issue.id,
        created=issue.created_at,
        updated=issue.updated_at,
        number=issue.effective_issue_number_text,
        title=issue.title,
        series=(issue.series_id, series_title, monitored),
        status=issue.status,
        manual_skip=issue.manual_skip,
        arcs=arcs,
        held=current.pending,
        release=(issue.store_date, issue.release_date, released),
        requested=body.status,
    )
    return issue, IssueIntentPreview(
        issue_id=issue.id,
        series_id=issue.series_id,
        series_title=series_title,
        number=issue.effective_issue_number_text,
        title=issue.title,
        current_status=current.status,
        current_manual_skip=issue.manual_skip,
        status=body.status,
        manual_skip=not wanted,
        series_monitored=monitored,
        monitored_arcs=len(arcs),
        waiting_review=current.pending,
        waiting_release=not released,
        eligible_before=eligible,
        eligible_after=wanted and (monitored or bool(arcs)) and released and not current.pending,
        requires_acquisition_confirmation=wanted,
        confirmation=proof,
    )


async def preview_issue(
    db: AsyncSession, key: ApiPrincipal, issue_id: int, body: IssueIntent
) -> IssueIntentPreview:
    _, preview = await _issue_plan(db, key, issue_id, body)
    return preview


async def apply_issue(
    db: AsyncSession, key: ApiPrincipal, issue_id: int, body: ConfirmIssueIntent
) -> IssueIntentResult:
    issue, plan = await _issue_plan(db, key, issue_id, body, body.confirmation)
    if not await set_monitoring(
        db, issue, wanted=not plan.manual_skip, expected=plan.current_status
    ):
        raise _conflict()
    # Preserve a distinct revision even for a skip/want cycle in one SQLite second.
    issue.updated_at = datetime.now(UTC)
    result = IssueIntentResult(issue_id=issue_id, status=plan.status, manual_skip=plan.manual_skip)
    committed_event(
        db,
        logger,
        "issue_monitoring_updated",
        issue_id=issue_id,
        series_id=plan.series_id,
        manual_skip=plan.manual_skip,
    )
    await db.commit()
    return result


async def preview_arc(
    db: AsyncSession,
    key: ApiPrincipal,
    arc_id: int,
    monitored: bool,
    confirmation: str | None = None,
) -> ArcMonitoringPreview:
    applying = confirmation is not None
    if applying:
        await reserve_writer(db)
    arc = await db.get(StoryArc, arc_id, with_for_update=applying, populate_existing=True)
    if arc is None:
        raise NotFoundError("StoryArc", arc_id)
    if arc.lifecycle != StoryArcLifecycle.ACTIVE or arc.monitored == monitored:
        raise _conflict()

    members = (
        select(
            IssueStoryArc.id,
            IssueStoryArc.issue_id,
            IssueStoryArc.resolution_state,
            IssueStoryArc.sequence_number,
            IssueStoryArc.source_ordinal,
        )
        .where(IssueStoryArc.story_arc_id == arc_id)
        .order_by(IssueStoryArc.id)
    )
    # Count one canonical issue once. A second monitored arc or the parent series
    # can keep an issue eligible even after this particular arc is paused.
    other_arc = (
        select(StoryArc.id)
        .where(monitored_arc_chapter(), StoryArc.id != arc_id, IssueStoryArc.issue_id == Issue.id)
        .correlate(Issue)
        .exists()
    )
    resolved = select(IssueStoryArc.issue_id).where(
        IssueStoryArc.story_arc_id == arc_id,
        IssueStoryArc.resolution_state == StoryArcResolutionState.RESOLVED,
    )
    issues = (
        select(
            Issue.id,
            Issue.series_id,
            Issue.updated_at,
            Issue.status,
            Issue.manual_skip,
            Issue.store_date,
            Issue.release_date,
            Series.monitored,
            other_arc.label("other_arc"),
            available_for_monitoring().label("available"),
            pending_review().label("held"),
            automatic_search_release_filter().label("released"),
        )
        .join(Series, Series.id == Issue.series_id)
        .where(Issue.id.in_(resolved))
        .order_by(Issue.id)
    )
    if applying:
        members = members.with_for_update()
        issues = issues.with_for_update()
    chapters = (await db.execute(members)).all()
    rows = (await db.execute(issues)).all()
    skips = held = future = before = after = 0
    for row in rows:
        if row.manual_skip:
            skips += 1
        elif not row.available or row.status not in (IssueStatus.WANTED, IssueStatus.SKIPPED):
            continue
        elif row.held:
            held += 1
        elif not row.released:
            future += 1
        else:
            elsewhere = row.other_arc or (row.monitored and row.status == IssueStatus.WANTED)
            before += int(arc.monitored or elsewhere)
            after += int(monitored or elsewhere)
    proof = monitoring_proof(
        key,
        "arc",
        confirmation,
        arc_id=arc_id,
        revision=arc.revision,
        title=arc.name,
        created=arc.created_at,
        monitored=arc.monitored,
        requested=monitored,
        chapters=[tuple(m) for m in chapters],
        issues=[tuple(r) for r in rows],
    )
    return ArcMonitoringPreview(
        arc_id=arc.id,
        title=arc.name,
        revision=arc.revision,
        monitored=monitored,
        membership_count=len(chapters),
        resolved_count=len(rows),
        manual_skips=skips,
        waiting_review=held,
        waiting_release=future,
        eligible_before=before,
        eligible_after=after,
        requires_acquisition_confirmation=monitored,
        confirmation=proof,
    )


async def apply_arc(
    db: AsyncSession, key: ApiPrincipal, arc_id: int, body: ConfirmMonitoring
) -> ArcMonitoringResult:
    plan = await preview_arc(db, key, arc_id, body.monitored, body.confirmation)
    try:
        arc = await StoryArcService().update(
            db, arc_id, expected_revision=plan.revision, monitored=plan.monitored
        )
    except StoryArcServiceError as exc:
        raise _conflict() from exc
    result = ArcMonitoringResult(arc_id=arc.id, monitored=arc.monitored, revision=arc.revision)
    committed_event(
        db,
        logger,
        "story_arc_monitoring_updated",
        story_arc_id=arc.id,
        monitored=arc.monitored,
        revision=arc.revision,
    )
    await db.commit()
    return result
