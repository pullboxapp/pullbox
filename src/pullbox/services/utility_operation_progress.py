"""Project utility queue jobs into the shared background activity contract."""

from __future__ import annotations

import json
from contextlib import suppress
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import delete, exists, select

from pullbox.models.operation_progress import (
    OperationProgress,
    OperationProgressState,
    OperationProgressTone,
    OperationProgressType,
    OperationProgressVisibility,
)
from pullbox.services.operation_progress import (
    OperationItemProgress,
    OperationProgressMeasure,
    OperationProgressUpdate,
    publish_operation_progress,
)
from pullbox.utilities.job_outcomes import (
    history_status_key,
    job_controls,
    job_url,
    requires_attention,
    result_url,
)
from pullbox.utilities.job_queue_state import TERMINAL_STATES
from pullbox.utilities.models import JobState, JobType, UtilityJob

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.utilities.models import UtilityJobItem


def _shared_state(
    state: JobState,
) -> tuple[OperationProgressState, OperationProgressTone, bool]:
    if state is JobState.ROLLED_BACK:
        return OperationProgressState.COMPLETED, OperationProgressTone.INFO, False
    if state is JobState.COMPLETED:
        return OperationProgressState.COMPLETED, OperationProgressTone.SUCCESS, False
    if state is JobState.FAILED:
        return OperationProgressState.FAILED, OperationProgressTone.DANGER, True
    if state is JobState.CANCELLED:
        return OperationProgressState.CANCELLED, OperationProgressTone.WARNING, False
    if state is JobState.PAUSED:
        return OperationProgressState.PAUSED, OperationProgressTone.WARNING, False
    if state is JobState.QUEUED:
        return OperationProgressState.QUEUED, OperationProgressTone.INFO, False
    if state in {JobState.CANCELLING, JobState.PAUSING}:
        return OperationProgressState.RUNNING, OperationProgressTone.WARNING, False
    return OperationProgressState.RUNNING, OperationProgressTone.INFO, False


def _display_filename(file_path: str | None) -> str | None:
    if not file_path:
        return None
    return file_path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def _current_item(item: UtilityJobItem | None) -> OperationItemProgress | None:
    if item is None:
        return None
    label = _display_filename(item.file_path) or f"Item {item.item_index + 1}"
    return OperationItemProgress(
        key=item.id,
        label=label,
        phase=item.operation,
        message="Processing",
        measure=OperationProgressMeasure(),
    )


def build_utility_operation_update(
    job: UtilityJob,
    *,
    current_item: UtilityJobItem | None = None,
    recovered: bool = False,
) -> OperationProgressUpdate:
    """Build a shared progress snapshot from the utility queue's durable state."""
    from pullbox.utilities.saved_previews import saved_analysis

    job_state = JobState(job.state)
    state, tone, attention = _shared_state(job_state)
    total = job.total_items
    processed = job.processed_items
    outcome = history_status_key(job)

    visibility = OperationProgressVisibility.PROMINENT
    if job.job_type == JobType.DB_CHECK_CLEANUP and job.created_by is None:
        visibility = OperationProgressVisibility.QUIET

    message = (job.error_message or "").removeprefix(
        "NEEDS_ATTENTION:"
    ).strip() or job_state.value.replace("_", " ").title()
    title = job.display_name
    source_label = "Utilities"
    details: dict[str, object] = {"outcome": outcome, "controls": job_controls(job)}
    detail_url = result_url(job) or job_url(job)
    phase = job_state.value.lower()
    unit = "items"
    if job.job_type == JobType.SERIES_METADATA_SYNC:
        config = json.loads(job.config)
        source_label = "Metadata synchronization"
        title = job.display_name.partition(": ")[2] or job.display_name
        message = config["status_message"]
        details["resume_at"] = config.get("resume_at")
        if provider := config.get("wait_provider"):
            label = "Comic Vine API" if provider == "ComicVine API" else provider
            message = f"Waiting for {label}" if label != "Provider" else "Waiting for provider"
        phase = config["phase"]
        unit = "issues"
        if phase == "overviews":
            source_label = "Metadata enrichment"
            detail_url = "/utilities/enrich-metadata/locg-overviews"
            unit = "overviews"
        elif phase == "artwork":
            source_label = "Artwork synchronization"
            detail_url = f"/utilities/rebuild-cover-cache?series_id={int(config['series_id'])}"
            unit = "images"
            if config.get("wait_reason"):
                details["wait_reason"] = config["wait_reason"]
                visibility = OperationProgressVisibility.PASSIVE
                if not config.get("resume_at"):
                    tone = OperationProgressTone.WARNING
        else:
            detail_url = f"/series/{int(config['series_id'])}"
    if job.job_type == JobType.SERIES_RESCAN:
        if job_state == JobState.RUNNING and total is None:
            message = "Inspecting local files and checking for duplicates"
        elif job_state == JobState.COMPLETED:
            message = f"Files needing review: {job.warning_count or 0}."
    if job.is_terminal:
        detail_url = job_url(job)
    if job_state == JobState.COMPLETED:
        attention = requires_attention(job)
        if outcome == "partial" or job.warning_count:
            tone = OperationProgressTone.WARNING
        if not job.error_message and job.job_type not in (
            JobType.SERIES_METADATA_SYNC,
            JobType.SERIES_RESCAN,
        ):
            parts = [f"{processed} of {total} processed" if total else f"{processed} processed"]
            if job.failed_items:
                parts.append(f"{job.failed_items} failed")
            if job.skipped_items:
                parts.append(f"{job.skipped_items} skipped")
            if job.warning_count:
                parts.append(f"Warnings: {job.warning_count}")
            message = " · ".join(parts)
    if analysis := saved_analysis(job):
        unit = analysis.unit
        if job_state == JobState.RUNNING and not total:
            message = "Preparing preview"
        if job_state == JobState.COMPLETED and not (job.failed_items or job.skipped_items):
            message = "Preview ready. No changes applied."
            detail_url = result_url(job) or detail_url
    return OperationProgressUpdate(
        operation_type=OperationProgressType.UTILITY,
        operation_key=job.id,
        group_key="utilities",
        revision=None,
        state=state,
        phase=phase,
        title=title,
        message=message,
        source_label=source_label,
        detail_url=detail_url,
        visibility=visibility,
        tone=tone,
        attention_required=attention,
        overall=OperationProgressMeasure(
            current=processed,
            total=total,
            percent=job.progress_pct if total else None,
            unit=unit,
        ),
        item=_current_item(current_item),
        work_clock=(
            None
            if job.job_type == JobType.SERIES_METADATA_SYNC or not job.started_at
            else "recover"
            if recovered
            else "track"
        ),
        detail_snapshot={
            **details,
            "job_type": str(job.job_type),
            "failed_items": job.failed_items or 0,
            "skipped_items": job.skipped_items or 0,
            "warning_count": job.warning_count or 0,
        },
    )


async def project_utility_operation_progress(
    session: AsyncSession,
    job: UtilityJob,
    *,
    current_item: UtilityJobItem | None = None,
    recovered: bool = False,
) -> None:
    """Persist the latest shared activity projection for a utility job."""
    await publish_operation_progress(
        session,
        build_utility_operation_update(job, current_item=current_item, recovered=recovered),
    )


async def reconcile_utility_activity(session: AsyncSession) -> None:
    """Repair stale live projections after recovery without replaying historical notices."""
    op = OperationProgress
    utility = op.operation_type == OperationProgressType.UTILITY
    job_key = UtilityJob.id == op.operation_key
    # Standalone operations (such as release refreshes) also use the utility family.
    await session.execute(
        delete(op)
        .where(
            utility,
            op.detail_snapshot["job_type"].as_string().in_(list(JobType)),
            ~exists().where(job_key),
        )
        .execution_options(synchronize_session=False)
    )
    live = [state for state in OperationProgressState if not state.is_terminal]
    jobs = await session.execute(
        select(UtilityJob, op.state)
        .outerjoin(op, utility & job_key)
        .where(UtilityJob.state.not_in(TERMINAL_STATES) | op.state.in_(live))
    )
    for job, projected in jobs:
        if (job.error_message or "").startswith("Held after database restore"):
            continue
        if projected == _shared_state(JobState(job.state))[0]:
            continue
        result = await publish_operation_progress(
            session, build_utility_operation_update(job, recovered=True)
        )
        if job.is_terminal and job.completed_at:
            # Rebuilding a stale spinner must not restart the completion grace period.
            with suppress(ValueError):
                result.operation.completed_at = datetime.fromisoformat(job.completed_at)
