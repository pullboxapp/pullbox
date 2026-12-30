"""Project provider checkpoints into Utilities and Activity in the same transaction."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.core.operation_logging import job_scope
from pullbox.models.series import Series
from pullbox.services.series_sync_diagnostics import SyncDiagnostics, clean, log_refresh
from pullbox.services.utility_operation_progress import project_utility_operation_progress
from pullbox.utilities.job_outcomes import history_status_key
from pullbox.utilities.models import JobState, JobType, UtilityJob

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
        if progress.notices:
            return progress.notices[-1]
        return "Synchronization stopped. Review the series and its provider links."
    if progress.phase == "finished":
        parts = [f"{progress.done} of {progress.total} issues checked."]
        if progress.matches:
            parts.append(f"Provider matches to review: {len(progress.matches)}.")
        if progress.review:
            parts.append(f"Issues to review: {progress.review}.")
        if progress.notices or progress.locg_access or progress.sidecar_outcome == "review":
            parts.append("Completed with notices.")
        if progress.files_queued:
            parts.append("File checks queued.")
        return " ".join(parts)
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
    diagnostics: SyncDiagnostics | None = None,
    previous_matches: set[tuple[object, ...]] | None = None,
    deferred: set[int] | None = None,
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
            display_name=clean(f"{label}: {title}")[:200],
            created_by=owner,
            created_at=now,
        )
        db.add(job)
    elif job.job_type != JobType.SERIES_METADATA_SYNC or job.is_terminal:
        raise ValueError("The metadata job is no longer active.")

    summary = diagnostics or SyncDiagnostics()
    progress = summary.projection(progress)
    message = clean(_message(progress))
    state = _state(progress, started)
    # A manual pause retains the worker's deadline, but never resumes on its own.
    scheduled = resume_at if state in (JobState.QUEUED, JobState.RUNNING) else None
    previous = json.loads(job.config or "{}")
    current = {
        "series_id": sid,
        "phase": progress.phase,
        "status_message": message,
        "resume_at": scheduled.isoformat() if scheduled else None,
        "wait_provider": wait_provider if scheduled else None,
        "match_count": len(progress.matches),
        "failure_count": len(progress.failures),
        "requires_review": bool(progress.review or progress.sidecar_outcome == "review"),
        "notice_count": len(progress.notices),
        "locg_access": progress.locg_access,
        "catalog": summary.catalog,
        "sidecars": progress.sidecar_counts,
    }
    job.config = json.dumps(current)
    job.state = state
    job.total_items = progress.total
    # A lookup failure is not the same as a candidate needing confirmation.
    # Count each checked issue at most once, even with several failed providers.
    failures = {
        f.issue_id
        for f in progress.failures
        if f.retryable or f.code in {"timeout", "unavailable", "invalid_response", "validation"}
    }
    job.failed_items = min(progress.done, len(failures - (deferred or set())))
    job.completed_items = progress.done - job.failed_items
    job.skipped_items = 0
    job.warning_count = (
        (len(progress.failures) or progress.review)
        + len(progress.notices)
        - int(bool(progress.notices) and progress.phase == "failed")
        + len(progress.matches)
        + int(progress.sidecar_outcome == "review")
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
    with job_scope(progress.run_id, summary.trace):
        log_refresh(
            db,
            sid,
            progress,
            summary,
            previous,
            current,
            failed=job.failed_items,
            outcome="waiting" if scheduled else history_status_key(job),
            previous_matches=previous_matches,
        )
    await db.flush()
    await project_utility_operation_progress(db, job)
