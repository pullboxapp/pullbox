"""Job queue manager — orchestrates utility job lifecycle.

Central singleton that manages job creation, state transitions,
startup recovery, batch dispatch, checkpointing, and job controls
(pause/resume/cancel/rollback). Only compatible readers may overlap.

State machine follows the DownloadState pattern from models/download.py
for cross-sprint consistency.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import ExitStack
from contextvars import copy_context
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: TC002
from sqlalchemy.pool import StaticPool

from pullbox.core.log_sanitizer import sanitize_log_string
from pullbox.core.operation_logging import committed_event, job_scope
from pullbox.services.utility_operation_progress import (
    project_utility_operation_progress,
    reconcile_utility_activity,
)
from pullbox.utilities.job_outcomes import history_status_key
from pullbox.utilities.job_queue_batch_processing import process_dispatch_batches
from pullbox.utilities.job_queue_cancellation import drain_task
from pullbox.utilities.job_queue_config import (
    get_utility_log_level,
    get_utility_worker_count,
)
from pullbox.utilities.job_queue_creation import build_queued_job, build_rollback_job
from pullbox.utilities.job_queue_dispatch_start import (
    load_job_trace,
    start_next_dispatch_job,
)
from pullbox.utilities.job_queue_finalization import (
    finalize_dispatch_job,
)
from pullbox.utilities.job_queue_item_preparation import (
    mark_item_generation_failed,
    prepare_dispatch_items,
)
from pullbox.utilities.job_queue_ordering import (
    build_resume_queue_order,
    next_queue_position,
    queued_jobs_in_order,
    resequence_queued_jobs,
)
from pullbox.utilities.job_queue_runtime_state import (
    load_dispatch_runtime_state,
)
from pullbox.utilities.job_queue_scheduling import MAX_READ_JOBS, ForegroundActivity
from pullbox.utilities.job_queue_state import (
    CANCELLABLE_STATES as _CANCELLABLE_STATES,
)
from pullbox.utilities.job_queue_state import (
    ROLLBACKABLE_STATES as _ROLLBACKABLE_STATES,
)
from pullbox.utilities.job_queue_state import (
    VALID_TRANSITIONS,
    lock_cleanup_control,
    lock_utility_writes,
    transition_job_state,
)
from pullbox.utilities.job_queue_worker_runtime import build_worker_runtime
from pullbox.utilities.logging_config import persist_runtime_utility_log
from pullbox.utilities.models import (
    ItemState,
    JobState,
    JobType,
    UtilityJob,
    UtilityJobItem,
)
from pullbox.utilities.saved_previews import analysis_for
from pullbox.utilities.worker_pool import WorkerPool

logger = structlog.get_logger(__name__)
__all__ = ["VALID_TRANSITIONS", "JobQueueManager"]

if TYPE_CHECKING:
    from pullbox.utilities.base_executor import JobExecutor


# ── JobQueueManager ───────────────────────────────────────────


class JobQueueManager:
    """Orchestrates utility job lifecycle with serial execution.

    Manages job creation, state machine enforcement, startup recovery,
    batch dispatch via WorkerPool, checkpointing, and job controls
    (pause, resume, cancel, rollback).
    """

    def __init__(
        self,
        session_factory: Any,
    ) -> None:
        self._session_factory = session_factory
        self._registry: dict[str, type[JobExecutor]] = {}
        bind = getattr(session_factory, "kw", {}).get("bind")
        single_connection = isinstance(getattr(bind, "pool", None), StaticPool)
        self._lanes = asyncio.Semaphore(1 if single_connection else MAX_READ_JOBS)
        self.foreground = ForegroundActivity()

    # ── Executor Registry ──────────────────────────────────────

    def register_executor(self, job_type: str, executor_class: type[JobExecutor]) -> None:
        """Register an executor class for a job type."""
        self._registry[job_type] = executor_class

    def get_executor(self, job_type: str) -> JobExecutor | None:
        """Look up and instantiate an executor for the given job type."""
        cls = self._registry.get(job_type)
        if cls is None:
            return None
        if job_type == JobType.ROLLBACK:
            return cls(executor_registry=self._registry)  # type: ignore[call-arg]
        if job_type == JobType.EXPORT_LIBRARY:
            from pullbox.utilities.executors.export_library import ExportLibraryExecutor

            if cls is ExportLibraryExecutor:
                return ExportLibraryExecutor(self._session_factory)
        return cls()

    async def _project_dispatch_progress(
        self,
        job_id: str,
        current_item_id: str | None = None,
    ) -> None:
        """Publish one utility snapshot from durable queue state."""
        async with self._session_factory() as session:
            job = await session.get(UtilityJob, job_id)
            if job is None:
                return
            current_item = (
                await session.get(UtilityJobItem, current_item_id)
                if current_item_id is not None
                else None
            )
            await project_utility_operation_progress(
                session,
                job,
                current_item=current_item,
            )
            await session.commit()

    async def _create_rollback_job(
        self,
        session: AsyncSession,
        job: UtilityJob,
        *,
        created_by: str | None = None,
    ) -> UtilityJob:
        """Create a queued rollback child job for ``job``."""
        if job.job_type == JobType.SERIES_RESCAN:
            raise ValueError("Rescans do not support rollback; source files were not changed.")
        if job.job_type == JobType.STORY_ARC_CLEANUP:
            raise ValueError("Story Arc deletion does not support utility rollback.")
        if job.job_type == JobType.FILE_CONVERT and job.state != JobState.CANCELLING:
            from pullbox.utilities import file_convert_receipts

            if json.loads(job.config or "{}").get(
                "file_paths"
            ) and job.id not in await file_convert_receipts.recoverable(session, [job.id]):
                raise ValueError(file_convert_receipts.NO_RECEIPT)
        if job.job_type == JobType.LIBRARY_PERMISSIONS:
            from pullbox.utilities.permission_recovery import (
                NO_RECEIPT,
                recoverable_permissions,
                unpack,
            )

            if unpack(job.config).get("run_mode") != "apply" or (
                job.state != JobState.CANCELLING
                and job.id not in await recoverable_permissions(session, [job.id])
            ):
                raise ValueError(NO_RECEIPT)
        if job.job_type == JobType.INTEGRITY_CHECK and job.state != JobState.CANCELLING:
            from pullbox.utilities.integrity_receipts import NO_RECEIPT as NO_INTEGRITY_RECEIPT
            from pullbox.utilities.integrity_receipts import recoverable_integrity

            if job.id not in await recoverable_integrity(session, [job.id]):
                raise ValueError(NO_INTEGRITY_RECEIPT)
        if job.job_type == JobType.DB_CHECK_CLEANUP:
            from pullbox.utilities.db_check_undo import recoverable_checks

            if job.id not in await recoverable_checks(session, [job.id]):
                raise ValueError("This job has no complete Database Check recovery record.")
        if job.job_type in {
            JobType.FILE_METADATA,
            JobType.METADATA_ENRICHMENT,
            JobType.SERIES_METADATA_SYNC,
        }:
            raise ValueError(
                "Metadata writes do not support utility rollback. "
                "Preview the current metadata before writing again."
            )
        existing_result = await session.execute(
            select(UtilityJob)
            .where(
                UtilityJob.parent_job_id == job.id,
                UtilityJob.job_type == JobType.ROLLBACK,
            )
            .order_by(UtilityJob.created_at.desc(), UtilityJob.id.desc())
            .limit(1)
        )
        existing = existing_result.scalar_one_or_none()
        if existing is not None and existing.state not in {JobState.FAILED, JobState.CANCELLED}:
            raise ValueError(
                "Rollback already queued or completed for this job. "
                "Delete the existing rollback entry before retrying."
            )

        rollback_job = build_rollback_job(
            job,
            queue_position=await next_queue_position(session),
            created_by=created_by,
        )
        session.add(rollback_job)
        await session.flush()
        await project_utility_operation_progress(session, rollback_job)
        committed_event(
            session,
            logger,
            "rollback_job_created",
            job_id=rollback_job.id,
            outcome="queued",
            rollback_job_id=rollback_job.id,
            parent_job_id=job.id,
        )
        return rollback_job

    @staticmethod
    def _persist_utility_log(
        session: AsyncSession,
        *,
        configured_level: str,
        job_id: str,
        level: str,
        message: str,
        item_id: str | None = None,
        file_path: str | None = None,
        extra: dict[str, Any] | None = None,
        worker_id: int | None = None,
        duration_ms: int | None = None,
    ) -> None:
        """Persist one utility log entry and mirror it to utilities.log."""
        persist_runtime_utility_log(
            session,
            configured_level=configured_level,
            job_id=job_id,
            item_id=item_id,
            level=level,
            message=message,
            file_path=file_path,
            extra=extra,
            worker_id=worker_id,
            duration_ms=duration_ms,
        )

    # ── State Machine ──────────────────────────────────────────

    def transition(self, job: UtilityJob, new_state: JobState) -> None:
        """Enforce valid state transitions and update timestamps.

        Raises:
            ValueError: If the transition is not allowed.
        """
        old = transition_job_state(job, new_state)
        logger.debug(
            "job_state_transition",
            database_result="staged",
            job_id=job.id,
            old=old.value,
            new=new_state.value,
        )

    # ── Job Creation ───────────────────────────────────────────

    @staticmethod
    async def create_job(
        session: AsyncSession,
        job_type: str,
        display_name: str,
        config: dict[str, Any],
        created_by: str | None = None,
        *,
        job_id: str | None = None,
    ) -> UtilityJob:
        """Create a new job and add it to the queue.

        Args:
            session: Active database session.
            job_type: One of the JobType enum values.
            display_name: Human-readable name for the UI.
            config: Job-specific configuration dict.
            created_by: Username who initiated the job.
            job_id: Optional server-derived ID for a receipt-bound submission.

        Returns:
            The created UtilityJob instance.
        """
        next_pos = await next_queue_position(session)

        job = build_queued_job(
            job_type=job_type,
            display_name=display_name,
            config=config,
            queue_position=next_pos,
            created_by=created_by,
            job_id=job_id,
        )
        session.add(job)
        await session.flush()
        await project_utility_operation_progress(session, job)

        # Keep job configuration strictly executor-owned. The first log row
        # carries the originating request across queue drains and restarts.
        if structlog.contextvars.get_contextvars().keys() & {
            "request_id",
            "operation_id",
            "run_id",
            "correlation_id",
        }:
            persist_runtime_utility_log(
                session,
                configured_level=await get_utility_log_level(session),
                job_id=job.id,
                level="INFO",
                message="Job queued.",
                extra={"job_type": job_type, "event": "job_created", "outcome": "queued"},
            )
        committed_event(
            session,
            logger,
            "job_created",
            outcome="queued",
            job_id=job.id,
            job_type=job_type,
            queue_position=next_pos,
        )
        return job

    # ── Dispatch ──────────────────────────────────────────────

    async def dispatch_next(self) -> None:
        """Drain runnable jobs and join any cooperating reader before returning."""
        try:
            async with asyncio.TaskGroup() as group:
                await self._dispatch_lane(group)
        except BaseExceptionGroup as failures:
            # Keep the original dispatch failure contract after joining all lanes.
            if len(failures.exceptions) == 1:
                raise failures.exceptions[0] from None
            raise

    async def _dispatch_lane(self, group: asyncio.TaskGroup) -> None:
        async with self._lanes:
            while True:
                await self.foreground.checkpoint()
                parent = copy_context()
                with ExitStack() as scope:
                    async with self._session_factory() as session:
                        start_result = await start_next_dispatch_job(
                            session,
                            scope=scope,
                            get_executor=self.get_executor,
                            get_utility_log_level=get_utility_log_level,
                            persist_log=self._persist_utility_log,
                            timestamp_factory=lambda: datetime.now(UTC).isoformat(),
                        )
                        if start_result.status == "idle":
                            return
                        if start_result.log_event is not None:
                            logger.info(
                                start_result.log_event,
                                database_result="committed",
                                outcome="started",
                                **start_result.log_context,
                            )
                        started_job = start_result.started_job
                        if started_job is None:
                            continue
                        current_job = await session.get(UtilityJob, started_job.job_id)
                        if current_job is not None:
                            await project_utility_operation_progress(session, current_job)
                            await session.commit()

                    job_id = started_job.job_id
                    job_type = started_job.job_type
                    executor = started_job.executor
                    raw_config = started_job.raw_config
                    config = json.loads(raw_config) if isinstance(raw_config, str) else raw_config
                    job_context: dict[str, Any] | None = None

                    async with self._session_factory() as session:
                        runtime = await load_dispatch_runtime_state(
                            session,
                            job_id=job_id,
                            job_type=job_type,
                            get_worker_count=get_utility_worker_count,
                            get_utility_log_level=get_utility_log_level,
                        )
                    summary = runtime.summary
                    worker_count = runtime.worker_count
                    if start_result.shareable and worker_count >= MAX_READ_JOBS:
                        # Reserve a fixed share so a later admission cannot oversubscribe.
                        worker_count //= MAX_READ_JOBS
                        if not self._lanes.locked():
                            group.create_task(self._dispatch_lane(group), context=parent)

                    try:
                        if "preview_kind" in config:
                            analysis = analysis_for(job_type, config)
                            if not analysis:
                                raise ValueError("Unsupported preview. Start a new preview.")
                            executor = analysis.executor()
                        prepared_items = await prepare_dispatch_items(
                            self._session_factory,
                            job_id=job_id,
                            executor=executor,
                            config=config,
                        )
                        if prepared_items is None:
                            continue
                        job_context = prepared_items.job_context
                    except Exception as exc:
                        async with self._session_factory() as session:
                            await mark_item_generation_failed(
                                session,
                                job_id=job_id,
                                exc=exc,
                            )
                        logger.error(
                            "job_item_generation_failed",
                            database_result="committed",
                            outcome="failed",
                            job_id=job_id,
                            error=str(exc),
                        )
                        continue

                    worker_runtime = build_worker_runtime(
                        executor=executor,
                        config=config,
                        job_context=job_context,
                        worker_count=worker_count,
                        worker_pool_factory=WorkerPool,
                    )
                    batch_size = worker_runtime.batch_size
                    worker_pool = worker_runtime.worker_pool
                    interrupted = False
                    dispatch_error: Exception | None = None
                    try:
                        async for pending_items in prepared_items.windows(
                            self._session_factory, job_id
                        ):
                            more = await process_dispatch_batches(
                                session_factory=self._session_factory,
                                job_id=job_id,
                                job_type=job_type,
                                executor=executor,
                                config=config,
                                job_context=job_context,
                                summary=summary,
                                pending_items=pending_items,
                                batch_size=batch_size,
                                worker_pool=worker_pool,
                                get_utility_log_level=get_utility_log_level,
                                persist_log=self._persist_utility_log,
                                project_progress=self._project_dispatch_progress,
                                before_batch=self.foreground.checkpoint,
                                logger=logger,
                                timestamp_factory=lambda: datetime.now(UTC).isoformat(),
                            )
                            if not more:
                                break
                    except asyncio.CancelledError:
                        interrupted = True
                    except Exception as exc:
                        dispatch_error = exc
                    finally:
                        await drain_task(
                            asyncio.create_task(asyncio.to_thread(worker_pool.shutdown))
                        )

                    async with self._session_factory() as session:
                        if dispatch_error is not None:
                            await self._record_dispatch_failure(session, job_id, dispatch_error)
                            continue
                        try:
                            finalization = await finalize_dispatch_job(
                                session,
                                job_id=job_id,
                                job_type=job_type,
                                executor=executor,
                                summary=summary,
                                config=config,
                                job_context=job_context,
                                get_utility_log_level=get_utility_log_level,
                                persist_log=self._persist_utility_log,
                                transition_job=self.transition,
                                project_progress=project_utility_operation_progress,
                            )
                        except Exception as exc:
                            await session.rollback()
                            await self._record_dispatch_failure(session, job_id, exc)
                            if interrupted:
                                raise asyncio.CancelledError from exc
                            continue
                        if finalization.log_event is not None:
                            logger.info(
                                finalization.log_event,
                                database_result="committed",
                                **finalization.log_context,
                            )
                    if interrupted:
                        raise asyncio.CancelledError

    # ── Startup Recovery ───────────────────────────────────────

    async def recover_interrupted_jobs(self, session: AsyncSession) -> int:
        """Recover jobs interrupted by a server crash.

        - RUNNING/PAUSING jobs → PAUSED
        - CANCELLING jobs -> CANCELLED, without replaying unfinished items
        - IN_PROGRESS items of interrupted jobs -> PENDING

        Returns:
            Number of jobs recovered.
        """
        result = await session.execute(
            select(UtilityJob).where(
                UtilityJob.job_type != JobType.SERIES_METADATA_SYNC,
                UtilityJob.state.in_([JobState.RUNNING, JobState.PAUSING, JobState.CANCELLING]),
            )
        )
        interrupted = list(result.scalars().all())

        for job in interrupted:
            with job_scope(job.id, await load_job_trace(session, job.id)):
                old_state = job.state
                if job.job_type == JobType.ROLLBACK:
                    from pullbox.utilities.file_convert_recovery import recover_rollback

                    await recover_rollback(session, job)
                if job.job_type in {JobType.LIBRARY_PERMISSIONS, JobType.ROLLBACK}:
                    from pullbox.utilities.permission_recovery import recover_permissions

                    await recover_permissions(session, job)
                if old_state == JobState.CANCELLING:
                    uncertain_items = (
                        await session.scalars(
                            select(UtilityJobItem).where(
                                UtilityJobItem.job_id == job.id,
                                UtilityJobItem.state == ItemState.IN_PROGRESS,
                            )
                        )
                    ).all()
                    for item in uncertain_items:
                        self._persist_utility_log(
                            session,
                            configured_level="INFO",
                            job_id=job.id,
                            item_id=item.id,
                            file_path=item.file_path,
                            level="WARNING",
                            message=(
                                "Work on this file was interrupted before its result was saved. "
                                "Inspect the source, output, and trash before retrying; "
                                "this cancellation will not replay the file."
                            ),
                            extra={
                                "previous_state": str(item.state),
                                "started_at": item.started_at,
                            },
                        )
                    job.warning_count = (job.warning_count or 0) + len(uncertain_items)
                    self.transition(job, JobState.CANCELLED)
                    self._persist_utility_log(
                        session,
                        configured_level="INFO",
                        job_id=job.id,
                        level="WARNING",
                        message=(
                            "Finished an interrupted cancellation after restart. "
                            "Completed work and rollback records were retained; "
                            "unfinished items will not be restarted. Check any file "
                            "that was in progress when the server stopped."
                        ),
                    )
                else:
                    job.state = JobState.PAUSED
                    job.paused_at = datetime.now(UTC).isoformat()
                await project_utility_operation_progress(session, job, recovered=True)
                committed_event(
                    session,
                    logger,
                    "job_recovered",
                    job_id=job.id,
                    old_state=old_state,
                    state=job.state,
                    outcome="cancelled" if job.state == JobState.CANCELLED else "paused",
                )

        # Reset any IN_PROGRESS items to PENDING
        await session.execute(
            update(UtilityJobItem)
            .where(
                UtilityJobItem.state == ItemState.IN_PROGRESS,
                UtilityJobItem.job_id.in_([job.id for job in interrupted]),
            )
            .values(
                state=ItemState.PENDING,
                started_at=None,
                completed_at=None,
                worker_id=None,
            )
        )

        await session.flush()

        if interrupted:
            committed_event(
                session, logger, "startup_recovery_complete", jobs_recovered=len(interrupted)
            )

        return len(interrupted)

    async def _record_dispatch_failure(
        self,
        session: AsyncSession,
        job_id: str,
        exc: Exception,
    ) -> None:
        """Close a stopped dispatcher without losing already committed item outcomes."""
        job = await session.get(UtilityJob, job_id)
        if job is None:
            return
        if job.state == JobState.CANCELLING:
            self.transition(job, JobState.CANCELLED)
        elif job.state in {JobState.RUNNING, JobState.PAUSING}:
            self.transition(job, JobState.FAILED)
        job.error_message = sanitize_log_string(f"Job finalization failed: {exc}")
        outcome = history_status_key(job)
        self._persist_utility_log(
            session,
            configured_level="INFO",
            job_id=job_id,
            level="ERROR",
            message=job.error_message,
            extra={
                "event": "job_finalization_failed",
                "outcome": outcome,
                "final_state": job.state,
            },
        )
        await project_utility_operation_progress(session, job)
        await session.commit()
        logger.error(
            "job_finalization_failed",
            database_result="committed",
            outcome=outcome,
            job_id=job_id,
            error=str(exc),
        )

    async def recover_and_dispatch(self) -> int:
        """Recover interrupted jobs, then restart serial dispatch for queued work."""
        from pullbox.services.issue_file_metadata_recovery import recover_file_metadata_jobs
        from pullbox.utilities.executors.mass_paired_conversion import recover_conversion_jobs

        await recover_file_metadata_jobs(self._session_factory)
        await recover_conversion_jobs(self._session_factory)
        async with self._session_factory() as session:
            recovered = await self.recover_interrupted_jobs(session)
            await reconcile_utility_activity(session)
            await session.commit()
        await self.dispatch_next()
        return recovered

    # ── Job Controls ───────────────────────────────────────────

    async def pause_job(self, session: AsyncSession, job_id: str) -> None:
        """Signal a running job to pause at the next item boundary.

        Transitions RUNNING → PAUSING. The execution loop checks this
        and completes the current item before transitioning to PAUSED.
        """
        job = await session.get(UtilityJob, job_id)
        if job is None:
            raise ValueError(f"Job not found: {job_id}")
        if job.job_type == JobType.STORY_ARC_CLEANUP:
            await lock_cleanup_control(session, job)
        self.transition(job, JobState.PAUSING)
        await session.flush()
        await project_utility_operation_progress(session, job)
        committed_event(session, logger, "job_pause_requested", job_id=job_id, outcome="pausing")

    async def resume_job(self, session: AsyncSession, job_id: str) -> None:
        """Resume a paused job by re-queuing ahead of fresh work.

        Resumed jobs stay ahead of never-started queued jobs while
        preserving the existing order of already-resumed jobs.
        """
        job = await session.get(UtilityJob, job_id)
        if job is None:
            raise ValueError(f"Job not found: {job_id}")

        if JobState(job.state) != JobState.PAUSED:
            raise ValueError(f"Can only resume PAUSED jobs, got: {job.state}")

        queued_jobs = await queued_jobs_in_order(session)

        # Use the direct state machine for PAUSED → RUNNING is valid,
        # but we want PAUSED → QUEUED (re-queue). Since PAUSED doesn't
        # transition to QUEUED in the table, we handle resume specially:
        # place resumed jobs ahead of never-started queued jobs while
        # preserving existing resume order.
        job.state = JobState.QUEUED
        ordered_jobs = build_resume_queue_order(job, queued_jobs)
        await resequence_queued_jobs(session, ordered_jobs)
        await project_utility_operation_progress(session, job)

        committed_event(
            session,
            logger,
            "job_resumed",
            job_id=job_id,
            outcome="queued",
            queue_position=job.queue_position,
        )

    async def cancel_job(
        self,
        session: AsyncSession,
        job_id: str,
        rollback: bool = False,
    ) -> None:
        """Cancel a job. For QUEUED/PAUSED jobs, transitions directly to CANCELLED.

        For RUNNING jobs, transitions to CANCELLING (the execution loop
        finishes the current batch first).

        If rollback=True, creates a new rollback job with parent_job_id.
        """
        await lock_utility_writes(session)
        job = await session.get(UtilityJob, job_id, with_for_update=True, populate_existing=True)
        if job is None:
            raise ValueError(f"Job not found: {job_id}")

        current = JobState(job.state)
        if rollback and "preview_kind" in json.loads(job.config or "{}"):
            raise ValueError("Cannot roll back a read-only preview.")
        if current in {JobState.CANCELLING, JobState.CANCELLED}:
            # Retrying the same request must neither restart work nor duplicate rollback.
            if rollback:
                existing = await session.scalar(
                    select(UtilityJob.id)
                    .where(
                        UtilityJob.parent_job_id == job_id,
                        UtilityJob.job_type == JobType.ROLLBACK,
                    )
                    .limit(1)
                )
                if existing is None:
                    await self._create_rollback_job(session, job)
            await project_utility_operation_progress(session, job)
            return
        if current not in _CANCELLABLE_STATES:
            raise ValueError(
                f"Cannot cancel job in state {current.value}. "
                f"Cancellable states: {', '.join(s.value for s in _CANCELLABLE_STATES)}"
            )

        if current in {JobState.RUNNING, JobState.PAUSING}:
            # Running jobs go through CANCELLING first
            self.transition(job, JobState.CANCELLING)
        else:
            # QUEUED and PAUSED can go directly to CANCELLED
            # QUEUED → CANCELLING → CANCELLED (two-step)
            self.transition(job, JobState.CANCELLING)
            self.transition(job, JobState.CANCELLED)

        await session.flush()
        await project_utility_operation_progress(session, job)

        if rollback:
            await self._create_rollback_job(session, job)

        pending = job.state == JobState.CANCELLING
        committed_event(
            session,
            logger,
            "job_cancel_requested" if pending else "job_cancelled",
            job_id=job_id,
            outcome="cancelling" if pending else "cancelled",
            rollback=rollback,
        )

    async def queue_rollback_job(
        self,
        session: AsyncSession,
        job_id: str,
        *,
        created_by: str | None = None,
    ) -> UtilityJob:
        """Queue a rollback child job for a completed or cancelled parent job."""
        await lock_utility_writes(session)
        job = await session.get(UtilityJob, job_id, with_for_update=True, populate_existing=True)
        if job is None:
            raise ValueError(f"Job not found: {job_id}")

        if job.job_type == JobType.ROLLBACK:
            raise ValueError("Cannot queue rollback for a rollback job")
        if "preview_kind" in json.loads(job.config or "{}"):
            raise ValueError("Cannot roll back a read-only preview.")

        current = JobState(job.state)
        if current not in _ROLLBACKABLE_STATES:
            raise ValueError(f"Can only rollback COMPLETED or CANCELLED jobs, got: {current.value}")

        return await self._create_rollback_job(session, job, created_by=created_by)
