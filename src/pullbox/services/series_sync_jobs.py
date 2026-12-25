"""Project provider checkpoints into Utilities and Activity in the same transaction."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.models.series import Series
from pullbox.services.utility_operation_progress import project_utility_operation_progress
from pullbox.utilities.models import JobState, JobType, UtilityJob, UtilityJobLog

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.schemas.series_metadata_links import SeriesSyncStatus


def _state(progress: SeriesSyncStatus, started: bool) -> JobState:
    if progress.phase == "finished":
        return JobState.COMPLETED
    if progress.phase == "failed":
        return JobState.FAILED
    if progress.phase == "cancelled":
        return JobState.CANCELLED
    if progress.paused:
        return JobState.PAUSED
    return JobState.RUNNING if started else JobState.QUEUED


def _message(progress: SeriesSyncStatus) -> str:
    if progress.phase == "cancelled":
        return "Cancelled. Completed changes were kept."
    if progress.phase == "failed":
        return "Synchronization stopped. Review the series and its provider links."
    if progress.phase == "finished":
        if progress.review:
            return f"Issues to review: {progress.review}. Open the series for details."
        if progress.matches or progress.notices or progress.locg_access:
            return "Completed with notices. Open the series for details."
        return "Issue checks complete." + (" File checks queued." if progress.files_queued else "")
    if progress.paused:
        if progress.pause_error:
            return progress.pause_error
        return f"Paused: {progress.wait_reason}" if progress.wait_reason else "Paused"
    if progress.waiting:
        return progress.wait_reason or "Waiting for the next catalog page"
    if progress.phase == "catalog":
        return "Checking the issue catalog"
    if progress.phase == "files":
        return "Checking covers and file synchronization"
    return "Retrying failed lookups" if progress.retrying else "Checking issue metadata"


async def project_sync(
    db: AsyncSession,
    sid: int,
    progress: SeriesSyncStatus,
    owner: str,
    *,
    started: bool,
    resume_at: datetime | None,
    wait_provider: str | None,
) -> None:
    """One job per run, not per issue. Retry runs retain the history of the original."""
    now = datetime.now(UTC).isoformat()
    job = await db.get(UtilityJob, progress.run_id, populate_existing=True)
    if job is None:
        series = (
            await db.execute(select(Series.title, Series.year_start).where(Series.id == sid))
        ).one_or_none()
        title = series.title if series else f"Series #{sid}"
        if series and series.year_start:
            title = f"{title} ({series.year_start})"
        label = "Retry metadata" if progress.retrying else "Sync metadata"
        job = UtilityJob(
            id=progress.run_id,
            job_type=JobType.SERIES_METADATA_SYNC,
            display_name=f"{label}: {title}"[:200],
            created_by=owner,
            created_at=now,
        )
        db.add(job)
    elif job.job_type != JobType.SERIES_METADATA_SYNC or job.is_terminal:
        raise ValueError("The metadata job is no longer active.")

    message = _message(progress)
    state = _state(progress, started)
    # A manual pause retains the worker's deadline, but never resumes on its own.
    scheduled = resume_at if state in (JobState.QUEUED, JobState.RUNNING) else None
    config = json.dumps(
        {
            "series_id": sid,
            "phase": progress.phase,
            "status_message": message,
            "resume_at": scheduled.isoformat() if scheduled else None,
            "wait_provider": wait_provider if scheduled else None,
        }
    )
    changed = job.state != state or job.config != config
    job.config = config
    job.state = state
    job.total_items = progress.total
    job.completed_items = progress.done
    job.failed_items = job.skipped_items = 0
    job.warning_count = (
        progress.review
        + len(progress.notices)
        + len(progress.matches)
        + int(bool(progress.locg_access))
        + int(bool(progress.pause_error))
    )
    if started and not job.started_at:
        job.started_at = now
    job.paused_at = (job.paused_at or now) if progress.paused else None
    if job.is_terminal:
        job.completed_at = now
    if state == JobState.FAILED:
        job.error_message = message
    if changed:
        level = "ERROR" if state == JobState.FAILED else "WARNING" if job.warning_count else "INFO"
        db.add(UtilityJobLog(job=job, timestamp=now, level=level, message=message))
    await db.flush()
    await project_utility_operation_progress(db, job)
