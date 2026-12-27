"""Import rollback orchestration helpers."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING

from sqlalchemy import and_, func, or_
from sqlalchemy import select as sa_select

from pullbox.core.exceptions import NotFoundError
from pullbox.models.import_job import (
    ImportControlRequest,
    ImportJob,
    ImportJobAction,
    ImportJobActionStatus,
    ImportJobStatus,
)
from pullbox.schemas.import_job import ImportProgressEvent
from pullbox.services.import_comicinfo_enrichment import comicinfo_enrichment_gate
from pullbox.services.import_file_edit_history import PRESERVED_EDIT_MESSAGE
from pullbox.services.import_job_actions import (
    StoryArcManagedPlacementRollbackDeferredError,
)
from pullbox.services.import_rollback_recovery import load_rollback_recovery
from pullbox.services.import_workflow_state import sync_progress_snapshot_state

if TYPE_CHECKING:
    from datetime import datetime

    from sqlalchemy.ext.asyncio import AsyncSession

ProgressCallback = Callable[[ImportProgressEvent], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class RollbackActionPlan:
    """Primitive rollback plan entry safe across flushes and helper calls."""

    action_id: int
    sequence_no: int
    action_type: str
    payload: dict[str, object]


RollbackAction = Callable[["AsyncSession", RollbackActionPlan], Awaitable[None]]
RestoreReviewState = Callable[["AsyncSession", int], Awaitable[None]]
RecomputeFileCounters = Callable[["AsyncSession", ImportJob], Awaitable[None]]
RecomputeSeriesCounters = Callable[["AsyncSession", ImportJob], Awaitable[None]]
LogImportEvent = Callable[..., Awaitable[None]]
EmitProgress = Callable[
    ["AsyncSession", ImportJob, ImportProgressEvent, ProgressCallback | None],
    Awaitable[None],
]
EstimateRemainingSeconds = Callable[["datetime | None", int], int | None]
JobStats = Callable[[ImportJob], dict[str, int]]

ROLLBACK_ACTION_PAGE_SIZE = 500
ROLLBACK_ACTION_CHECKPOINT_SIZE = 25
ROLLBACK_PROGRESS_MIN_INTERVAL_SECONDS = 1.0
_RETRIABLE_FAILED_ACTION_TYPES = ("library_file_placement_started",)


async def _count_completed_rollback_actions(session: AsyncSession, job_id: int) -> int:
    count = await session.scalar(
        sa_select(func.count(ImportJobAction.id)).where(
            ImportJobAction.import_job_id == job_id,
            ImportJobAction.status == ImportJobActionStatus.COMPLETED,
        )
    )
    return int(count or 0)


async def _load_rollback_action_status_counts(
    session: AsyncSession,
    job_id: int,
) -> dict[ImportJobActionStatus, int]:
    """Return the durable whole-journal state, including prior attempts."""
    result = await session.execute(
        sa_select(ImportJobAction.status, func.count(ImportJobAction.id))
        .where(ImportJobAction.import_job_id == job_id)
        .group_by(ImportJobAction.status)
    )
    return {status: int(count or 0) for status, count in result.all()}


async def _iter_completed_rollback_actions(
    session: AsyncSession,
    job_id: int,
) -> AsyncIterator[RollbackActionPlan]:
    """Yield bounded reverse-order journal pages with a stable keyset cursor."""
    cursor: tuple[int, int] | None = None
    while True:
        statement = sa_select(ImportJobAction).where(
            ImportJobAction.import_job_id == job_id,
            ImportJobAction.status == ImportJobActionStatus.COMPLETED,
        )
        if cursor is not None:
            sequence_no, action_id = cursor
            statement = statement.where(
                or_(
                    ImportJobAction.sequence_no < sequence_no,
                    and_(
                        ImportJobAction.sequence_no == sequence_no,
                        ImportJobAction.id < action_id,
                    ),
                )
            )
        result = await session.execute(
            statement.order_by(
                ImportJobAction.sequence_no.desc(),
                ImportJobAction.id.desc(),
            ).limit(ROLLBACK_ACTION_PAGE_SIZE)
        )
        page = [
            RollbackActionPlan(
                action_id=action.id,
                sequence_no=action.sequence_no,
                action_type=action.action_type,
                payload=dict(action.payload or {}),
            )
            for action in result.scalars().all()
        ]
        if not page:
            return
        cursor = (page[-1].sequence_no, page[-1].action_id)
        for action in page:
            yield action
        if len(page) < ROLLBACK_ACTION_PAGE_SIZE:
            return


async def _iter_retriable_failed_rollback_actions(
    session: AsyncSession,
    job_id: int,
) -> AsyncIterator[RollbackActionPlan]:
    """Replay collision starts once their earlier destination owner is removed."""
    cursor: tuple[int, int] | None = None
    while True:
        statement = sa_select(ImportJobAction).where(
            ImportJobAction.import_job_id == job_id,
            ImportJobAction.status == ImportJobActionStatus.ROLLBACK_FAILED,
            ImportJobAction.action_type.in_(_RETRIABLE_FAILED_ACTION_TYPES),
        )
        if cursor is not None:
            sequence_no, action_id = cursor
            statement = statement.where(
                or_(
                    ImportJobAction.sequence_no < sequence_no,
                    and_(
                        ImportJobAction.sequence_no == sequence_no,
                        ImportJobAction.id < action_id,
                    ),
                )
            )
        result = await session.execute(
            statement.order_by(
                ImportJobAction.sequence_no.desc(),
                ImportJobAction.id.desc(),
            ).limit(ROLLBACK_ACTION_PAGE_SIZE)
        )
        page = [
            RollbackActionPlan(
                action_id=action.id,
                sequence_no=action.sequence_no,
                action_type=action.action_type,
                payload=dict(action.payload or {}),
            )
            for action in result.scalars().all()
        ]
        if not page:
            return
        cursor = (page[-1].sequence_no, page[-1].action_id)
        for action in page:
            yield action
        if len(page) < ROLLBACK_ACTION_PAGE_SIZE:
            return


async def rollback_import_job(
    session: AsyncSession,
    job_id: int,
    *,
    rollback_action: RollbackAction,
    restore_review_state: RestoreReviewState,
    recompute_series_counters: RecomputeSeriesCounters,
    recompute_file_counters: RecomputeFileCounters,
    log_event: LogImportEvent,
    emit_progress: EmitProgress,
    estimate_remaining_seconds: EstimateRemainingSeconds,
    job_stats: JobStats,
    progress_callback: ProgressCallback | None = None,
) -> bool:
    """Rollback durable import actions in reverse execution order."""
    from pullbox.tasks.import_archive_recovery import recover_import_archive_publications

    async with comicinfo_enrichment_gate():
        await recover_import_archive_publications(session, job_id=job_id)
        return await _rollback_import_job_while_enrichment_fenced(
            session,
            job_id,
            rollback_action=rollback_action,
            restore_review_state=restore_review_state,
            recompute_series_counters=recompute_series_counters,
            recompute_file_counters=recompute_file_counters,
            log_event=log_event,
            emit_progress=emit_progress,
            estimate_remaining_seconds=estimate_remaining_seconds,
            job_stats=job_stats,
            progress_callback=progress_callback,
        )


async def _rollback_import_job_while_enrichment_fenced(
    session: AsyncSession,
    job_id: int,
    *,
    rollback_action: RollbackAction,
    restore_review_state: RestoreReviewState,
    recompute_series_counters: RecomputeSeriesCounters,
    recompute_file_counters: RecomputeFileCounters,
    log_event: LogImportEvent,
    emit_progress: EmitProgress,
    estimate_remaining_seconds: EstimateRemainingSeconds,
    job_stats: JobStats,
    progress_callback: ProgressCallback | None = None,
) -> bool:
    """Execute rollback while holding the process-local filesystem fence."""
    job = await session.get(ImportJob, job_id)
    if job is None:
        raise NotFoundError("ImportJob", job_id)

    total = await _count_completed_rollback_actions(session, job_id)
    await log_event(
        session,
        job_id,
        "INFO",
        "import_rollback_started",
        message=f"Rolling back {total} recorded import actions.",
        action_count=total,
    )
    await emit_progress(
        session,
        job,
        ImportProgressEvent(
            job_id=job.id,
            status=ImportJobStatus.ROLLING_BACK,
            phase="rollback",
            progress=0,
            message=f"Rolling back 0/{total} actions...",
            estimated_seconds_remaining=None,
            **job_stats(job),
        ),
        progress_callback,
    )
    idx = 0
    last_progress_emit_at = monotonic()
    async for action in _iter_completed_rollback_actions(session, job_id):
        await log_event(
            session,
            job_id,
            "DEBUG",
            "import_rollback_action_started",
            message=(
                f"Rolling back action {idx + 1}/{total}: "
                f"{action.action_type} #{action.sequence_no}."
            ),
            action_index=idx + 1,
            action_count=total,
            action_type=action.action_type,
            sequence_no=action.sequence_no,
        )
        deferred_error: StoryArcManagedPlacementRollbackDeferredError | None = None
        action_error: Exception | None = None
        try:
            async with session.begin_nested():
                try:
                    await rollback_action(session, action)
                except StoryArcManagedPlacementRollbackDeferredError as exc:
                    # Cooperative placement cancellation persists its request before
                    # yielding. Swallow only this control-flow exception inside the
                    # savepoint so the request remains durable.
                    deferred_error = exc
        except Exception as exc:
            # The savepoint rolls back partial database mutations from this action
            # without discarding earlier successful rollback work. Filesystem changes
            # cannot be inferred safely, so the journal row becomes manual recovery.
            action_error = exc

        if deferred_error is not None:
            progress = int((idx / max(total, 1)) * 100)
            sync_progress_snapshot_state(
                job,
                status=ImportJobStatus.ROLLING_BACK,
                mode="rollback",
                phase="story_arc_placements",
                progress=progress,
                message="Waiting for an in-progress story-arc placement to stop safely...",
            )
            snapshot = dict(job.progress_snapshot or {})
            snapshot["story_arc_rollback_waiting_work_id"] = deferred_error.work_id
            job.progress_snapshot = snapshot
            job.story_arc_rollback_waiting_work_id = deferred_error.work_id
            await session.flush()
            await log_event(
                session,
                job_id,
                "INFO",
                "import_rollback_waiting_for_story_arc_placement",
                message="Rollback is waiting for in-progress story-arc placement work.",
                action_index=idx + 1,
                action_count=total,
                action_type=action.action_type,
                sequence_no=action.sequence_no,
                sync_work_id=deferred_error.work_id,
            )
            await session.commit()
            return False

        current_action = await session.get(ImportJobAction, action.action_id)
        if action_error is not None:
            if current_action is not None:
                current_action.status = ImportJobActionStatus.ROLLBACK_FAILED
                current_action.error_message = str(action_error) or type(action_error).__name__
                current_action.rolled_back_at = None
                await session.flush()
            await log_event(
                session,
                job_id,
                "ERROR",
                "import_rollback_action_failed",
                message=(f"Rollback action failed: {action.action_type} #{action.sequence_no}."),
                action_index=idx + 1,
                action_count=total,
                action_type=action.action_type,
                sequence_no=action.sequence_no,
                error=str(action_error),
            )
        elif (
            current_action is not None
            and current_action.status == ImportJobActionStatus.ROLLBACK_FAILED
        ):
            preserved = current_action.error_message == PRESERVED_EDIT_MESSAGE
            await log_event(
                session,
                job_id,
                "INFO" if preserved else "ERROR",
                "import_rollback_action_preserved"
                if preserved
                else "import_rollback_action_failed",
                message=(
                    current_action.error_message
                    if preserved
                    else f"Rollback action failed: {action.action_type} #{action.sequence_no}."
                ),
                action_index=idx + 1,
                action_count=total,
                action_type=action.action_type,
                sequence_no=action.sequence_no,
                error=current_action.error_message or "Manual recovery is required.",
            )
        else:
            await log_event(
                session,
                job_id,
                "DEBUG",
                "import_rollback_action_completed",
                message=(
                    f"Rolled back action {idx + 1}/{total}: "
                    f"{action.action_type} #{action.sequence_no}."
                ),
                action_index=idx + 1,
                action_count=total,
                action_type=action.action_type,
                sequence_no=action.sequence_no,
            )
        idx += 1
        page_checkpoint = idx % ROLLBACK_ACTION_CHECKPOINT_SIZE == 0 or idx == total
        if not page_checkpoint:
            continue
        now = monotonic()
        should_emit_progress = (
            idx == total or now - last_progress_emit_at >= ROLLBACK_PROGRESS_MIN_INTERVAL_SECONDS
        )
        if should_emit_progress:
            progress = int((idx / max(total, 1)) * 100)
            await emit_progress(
                session,
                job,
                ImportProgressEvent(
                    job_id=job.id,
                    status=ImportJobStatus.ROLLING_BACK,
                    phase="rollback",
                    progress=progress,
                    message=f"Rolling back {idx}/{total} actions...",
                    estimated_seconds_remaining=estimate_remaining_seconds(
                        job.import_started_at,
                        progress,
                    ),
                    **job_stats(job),
                ),
                progress_callback,
            )
            last_progress_emit_at = now
        else:
            await session.commit()

    # A failed placement start can point at a destination still owned by an
    # earlier completed action. The first reverse pass must preserve that path;
    # after the owner action is reversed, one bounded replay can prove the
    # destination is gone and close the start record as a safe no-op. Changed or
    # otherwise unproven destinations remain failed after this replay.
    async for action in _iter_retriable_failed_rollback_actions(session, job_id):
        retry_action_error: Exception | None = None
        try:
            async with session.begin_nested():
                await rollback_action(session, action)
        except Exception as exc:
            retry_action_error = exc

        current_action = await session.get(ImportJobAction, action.action_id)
        if retry_action_error is not None and current_action is not None:
            current_action.status = ImportJobActionStatus.ROLLBACK_FAILED
            current_action.error_message = (
                str(retry_action_error) or type(retry_action_error).__name__
            )
            current_action.rolled_back_at = None
            await session.flush()
        if (
            current_action is not None
            and current_action.status is ImportJobActionStatus.ROLLED_BACK
        ):
            await log_event(
                session,
                job_id,
                "DEBUG",
                "import_rollback_action_retry_completed",
                message=(
                    "Rolled back a deferred placement-start action after its earlier "
                    "destination owner was removed."
                ),
                action_type=action.action_type,
                sequence_no=action.sequence_no,
            )
        await session.commit()

    action_status_counts = await _load_rollback_action_status_counts(session, job_id)
    rollback_action_count = sum(action_status_counts.values())
    rolled_back_count = action_status_counts.get(ImportJobActionStatus.ROLLED_BACK, 0)
    failed_count = action_status_counts.get(ImportJobActionStatus.ROLLBACK_FAILED, 0)
    if failed_count > 0:
        recovery = await load_rollback_recovery(session, job, failed_count)
        preserved_count = recovery.preserved_count
        manual_recovery_count = recovery.count
        await recompute_series_counters(session, job)
        await recompute_file_counters(session, job)
        message = _incomplete_rollback_message(
            rolled_back_count=rolled_back_count,
            manual_recovery_count=manual_recovery_count,
            preserved_count=preserved_count,
            file_message=recovery.file_message,
        )
        progress = round(
            ((rolled_back_count + preserved_count) / max(rollback_action_count, 1)) * 100
        )
        job.status = ImportJobStatus.FAILED
        job.control_request = ImportControlRequest.NONE
        job.error_message = message
        job.story_arc_placement_followup_pending = False
        job.story_arc_rollback_waiting_work_id = None
        sync_progress_snapshot_state(
            job,
            status=ImportJobStatus.FAILED,
            mode="rollback",
            phase="rollback_preserved" if not manual_recovery_count else "rollback_incomplete",
            progress=progress,
            message=message,
        )
        snapshot = dict(job.progress_snapshot or {})
        snapshot.update(
            {
                "rollback_action_count": rollback_action_count,
                "rollback_actions_rolled_back": rolled_back_count,
                "rollback_manual_recovery_count": manual_recovery_count,
                "rollback_manual_recovery_action_count": recovery.action_count,
                "rollback_manual_recovery_file_count": recovery.file_count,
                "rollback_preserved_action_count": preserved_count,
            }
        )
        job.progress_snapshot = snapshot
        await session.flush()
        await log_event(
            session,
            job_id,
            "WARNING" if not manual_recovery_count else "ERROR",
            "import_rollback_preserved"
            if not manual_recovery_count
            else "import_rollback_incomplete",
            message=message,
            action_count=rollback_action_count,
            rolled_back_count=rolled_back_count,
            manual_recovery_count=manual_recovery_count,
            manual_recovery_action_count=recovery.action_count,
            manual_recovery_file_count=recovery.file_count,
            preserved_action_count=preserved_count,
        )
        # True means the reverse walk reached a terminal state. The FAILED job
        # and durable snapshot distinguish incomplete rollback from success.
        return True

    await restore_review_state(session, job_id)
    await recompute_series_counters(session, job)
    await recompute_file_counters(session, job)
    cancelled_during_rollback = job.control_request == ImportControlRequest.CANCEL
    job.status = (
        ImportJobStatus.CANCELLED if cancelled_during_rollback else ImportJobStatus.ROLLED_BACK
    )
    job.control_request = ImportControlRequest.NONE
    job.error_message = "Import cancelled by user." if cancelled_during_rollback else None
    job.progress_snapshot = {}
    job.story_arc_placement_followup_pending = False
    job.story_arc_rollback_waiting_work_id = None
    await session.flush()
    await log_event(
        session,
        job_id,
        "INFO",
        "import_cancelled_after_rollback"
        if cancelled_during_rollback
        else "import_rollback_completed",
        message=(
            "Import cancellation rollback completed."
            if cancelled_during_rollback
            else f"Rollback completed for {total} recorded actions."
        ),
        action_count=total,
    )
    return True


def _incomplete_rollback_message(
    *,
    rolled_back_count: int,
    manual_recovery_count: int,
    preserved_count: int = 0,
    file_message: str | None = None,
) -> str:
    if file_message:
        return f"Rollback incomplete: {file_message} Pullbox preserved the affected data."
    if preserved_count:
        return (
            f"Rollback partially applied: {rolled_back_count} actions reversed; "
            f"{preserved_count} preserved to keep files edited after import "
            "and their library records. "
            + (
                f"{manual_recovery_count} other actions need manual recovery."
                if manual_recovery_count
                else "The edited files need no repair."
            )
        )
    if rolled_back_count <= 0:
        action_word = "action" if manual_recovery_count == 1 else "actions"
        require_word = "requires" if manual_recovery_count == 1 else "require"
        return (
            f"Rollback incomplete: {manual_recovery_count} {action_word} {require_word} "
            "manual recovery. Pullbox preserved the affected data."
        )
    rolled_back_word = "action was" if rolled_back_count == 1 else "actions were"
    require_word = "requires" if manual_recovery_count == 1 else "require"
    return (
        f"Rollback incomplete: {rolled_back_count} {rolled_back_word} rolled back; "
        f"{manual_recovery_count} {require_word} manual recovery. "
        "Pullbox preserved the affected data."
    )
