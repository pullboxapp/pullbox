"""Publish the cover worker's checkpoints as artwork-only series synchronization jobs."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import structlog
from sqlalchemy import select

from pullbox.models.series import Series
from pullbox.services.utility_operation_progress import project_utility_operation_progress
from pullbox.utilities.models import JobState, JobType, UtilityJob, UtilityJobLog

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.provider_cache import MetadataProviderCacheEntry


logger = structlog.get_logger(__name__)


def record_repair(
    db: AsyncSession, run: str, sid: int, iid: int, action: str, reason: str, attempts: int
) -> None:
    # Never log untrusted labels, URLs, paths, or exception messages.
    target = f"Issue ID {iid}" if iid > 0 else f"Artwork ID {iid}" if iid else "Series cover"
    warning = action == "skipped"
    db.add(
        UtilityJobLog(
            job_id=run,
            timestamp=datetime.now(UTC).isoformat(),
            level="WARNING" if warning else "INFO",
            message=f"{target} {action}: {reason}",
        )
    )
    log = logger.warning if warning else logger.info
    log(
        "artwork_repair_decision",
        job_id=run,
        series_id=sid,
        artwork_id=iid,
        action=action,
        replans=attempts,
        reason=reason,
    )


def _status(data: dict[str, Any], waiting: str | None) -> tuple[JobState, str]:
    if data["cancelled"]:
        if data.get("expired"):
            return JobState.CANCELLED, "Artwork plan expired. Saved images were kept."
        return JobState.CANCELLED, "Cancelled. Saved images were kept."
    if not data["pending"]:
        current = f"{data['satisfied']} already current, " if data.get("satisfied") else ""
        return JobState.COMPLETED, f"{data['saved']} saved, {current}{data['skipped']} skipped."
    if data.get("paused"):
        return JobState.PAUSED, "Artwork paused. Resume to continue."
    if waiting:
        messages = {
            "access": (
                "Waiting for LOCG access. Verify in Settings > Metadata, "
                "then choose Resume artwork."
            ),
            "cooldown": "Waiting for the LOCG artwork cooldown",
            "artwork_403": "LOCG artwork returned HTTP 403",
            "metadata": "Waiting for LOCG metadata access. Check Settings > Metadata.",
            "disabled": "LOCG is disabled. Check Settings > Metadata.",
            "proxy": "Check the LOCG connection in Settings > Metadata.",
            "history": "Waiting for LOCG request history",
        }
        return JobState.RUNNING, messages.get(waiting, "Waiting for LOCG artwork")
    if not data.get("started"):
        return JobState.QUEUED, "Waiting for the artwork worker"
    return JobState.RUNNING, "Checking and saving artwork"


async def stop_artwork(
    db: AsyncSession, work: MetadataProviderCacheEntry, *, expired: bool = False
) -> None:
    work.request = {"active": False}
    work.payload = {
        **work.payload,
        "pending": [],
        "guards": {},
        "waiting": [],
        "paused": False,
        "cancelled": True,
        "expired": expired,
    }
    if not expired or work.payload.get("job_id"):
        await project_artwork(db, work)


async def project_artwork(db: AsyncSession, work: MetadataProviderCacheEntry) -> None:
    """The cover worker owns dispatch. The utility queue is a view, not a second worker."""
    sid = int(work.cache_key)
    now = datetime.now(UTC).isoformat()
    if not work.payload.get("job_id"):
        work.payload = {**work.payload, "job_id": uuid4().hex}
    data = work.payload
    job = await db.get(UtilityJob, data["job_id"])
    if job is None:
        series = (
            await db.execute(select(Series.title, Series.year_start).where(Series.id == sid))
        ).one_or_none()
        title = series.title if series else f"Series #{sid}"
        if series and series.year_start:
            title += f" ({series.year_start})"
        job = UtilityJob(
            id=data["job_id"],
            job_type=JobType.SERIES_METADATA_SYNC,
            display_name=f"Sync artwork: {title}"[:200],
            created_at=work.fetched_at.isoformat() if work.fetched_at else now,
        )
        db.add(job)
    elif job.is_terminal or not job.is_artwork_sync or job.sync_fields["series_id"] != sid:
        raise ValueError("The artwork job is no longer active.")

    waiting = (
        data.get("wait_reason") if work.request.get("waiting_only") and data["pending"] else None
    )
    state, message = _status(data, waiting)
    if state != JobState.RUNNING:
        waiting = None
    config = json.dumps(
        {
            "phase": "artwork",
            "series_id": sid,
            "status_message": message,
            "wait_reason": waiting,
            "resume_at": data.get("retry_at") if waiting else None,
        }
    )
    changed = job.state != state or job.config != config
    job.state = state
    job.config = config
    job.total_items = data["total"]
    job.completed_items = data["saved"] + data.get("satisfied", 0)
    job.skipped_items = job.warning_count = data["skipped"]
    job.failed_items = 0
    if not job.started_at and (data.get("started") or waiting):
        job.started_at = now
    job.paused_at = (job.paused_at or now) if state == JobState.PAUSED else None
    if job.is_terminal:
        job.completed_at = now
    if changed:
        db.add(
            UtilityJobLog(
                job=job,
                timestamp=now,
                level="WARNING" if job.warning_count else "INFO",
                message=message,
            )
        )
    await db.flush()
    await project_utility_operation_progress(db, job)
