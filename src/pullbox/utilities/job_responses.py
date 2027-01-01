"""Utility job API response mapping helpers."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import func, select

from pullbox.models.operation_progress import OperationProgress, OperationProgressType
from pullbox.services.operation_progress import work_elapsed_ms
from pullbox.services.scheduled_activity import active_sweeps
from pullbox.utilities.job_outcomes import history_status_key, job_controls
from pullbox.utilities.job_queue_state import TERMINAL_STATES
from pullbox.utilities.models import JobState, UtilityJob
from pullbox.utilities.schemas import (
    ActiveQueueResponse,
    JobDetailResponse,
    JobResponse,
    QueueStatusResponse,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sqlalchemy.ext.asyncio import AsyncSession


def job_to_response(job: UtilityJob) -> JobResponse:
    """Map a utility job ORM model to the public summary response."""
    return JobResponse(
        **job.sync_fields,
        controls=job_controls(job),
        processed_items=job.processed_items,
        outcome=history_status_key(job),
        id=job.id,
        job_type=job.job_type,
        display_name=job.display_name,
        state=job.state,
        total_items=job.total_items,
        completed_items=job.completed_items,
        failed_items=job.failed_items,
        skipped_items=job.skipped_items,
        warning_count=job.warning_count,
        queue_position=job.queue_position,
        created_at=job.created_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
        created_by=job.created_by,
        error_message=job.error_message,
        parent_job_id=job.parent_job_id,
        progress_pct=job.progress_pct,
    )


def job_detail_to_response(job: UtilityJob) -> JobDetailResponse:
    """Map a utility job ORM model to the public detail response."""
    return JobDetailResponse(**job_to_response(job).model_dump(), config=job.config)


def queue_status_to_response(counts: Mapping[str, int]) -> QueueStatusResponse:
    """Map grouped utility job state counts to the queue status response."""
    return QueueStatusResponse(
        queued=counts.get(JobState.QUEUED, 0),
        running=sum(
            counts.get(s, 0)
            for s in (
                JobState.RUNNING,
                JobState.CANCELLING,
                JobState.PAUSING,
                JobState.ROLLING_BACK,
            )
        ),
        paused=counts.get(JobState.PAUSED, 0),
        total_completed=sum(counts.get(s, 0) for s in TERMINAL_STATES),
    )


async def queue_stats(
    session: AsyncSession, *, scheduled_count: int | None = None
) -> QueueStatusResponse:
    result = await session.execute(
        select(UtilityJob.state, func.count()).group_by(UtilityJob.state)
    )
    stats = queue_status_to_response({state: n for state, n in result})
    stats.running += (
        len(await active_sweeps(session)) if scheduled_count is None else scheduled_count
    )
    return stats


async def active_queue(session: AsyncSession) -> ActiveQueueResponse:
    """Filter before ordering: a long wait may span hundreds of finished jobs."""
    op_model = OperationProgress
    jobs = await session.execute(
        select(UtilityJob, op_model)
        .outerjoin(
            op_model,
            (op_model.operation_type == OperationProgressType.UTILITY)
            & (op_model.operation_key == UtilityJob.id),
        )
        .where(UtilityJob.state.not_in(TERMINAL_STATES))
        .order_by(UtilityJob.queue_position.asc().nullslast(), UtilityJob.created_at, UtilityJob.id)
    )
    active = []
    now = datetime.now(UTC)
    for job, progress in jobs:
        row = job_to_response(job)
        if progress is not None and (elapsed := work_elapsed_ms(progress, now)) is not None:
            row.elapsed_seconds = elapsed / 1000
            row.eta_seconds = progress.eta_seconds if job.state == JobState.RUNNING else None
        active.append(row)
    scheduled = await active_sweeps(session)
    for op in scheduled:
        resume = op.detail_snapshot.get("resume_at")
        active.append(
            JobResponse(
                id=op.operation_key,
                task_id=str(op.detail_snapshot["task_id"]),
                job_type="scheduled_task",
                state=JobState.RUNNING,
                display_name=op.title,
                status_message=op.message,
                outcome=op.state.value,
                started_at=op.started_at.isoformat() if op.started_at else None,
                total_items=op.overall_total,
                processed_items=op.overall_current or 0,
                progress_pct=op.overall_percent or 0,
                resume_at=resume if isinstance(resume, str) else None,
            )
        )
    return ActiveQueueResponse(
        jobs=active, stats=await queue_stats(session, scheduled_count=len(scheduled))
    )
