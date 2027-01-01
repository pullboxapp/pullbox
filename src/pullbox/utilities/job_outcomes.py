"""Shared utility outcomes and controls, distinct from the worker lifecycle state."""

import json
import re
from urllib.parse import quote

from sqlalchemy import ColumnElement, and_, func

from pullbox.utilities.models import JobState, JobType, UtilityJob
from pullbox.utilities.saved_previews import saved_analysis

_REVIEW_JOBS = (JobType.FILE_METADATA, JobType.SERIES_RESCAN)
_PARTIAL_ON_WARNING = (*_REVIEW_JOBS, JobType.SERIES_METADATA_SYNC)


def job_controls(job: UtilityJob) -> list[str]:
    if job.state == JobState.PAUSED:
        return ["resume", "cancel"]
    if job.is_pausable or (
        job.state == JobState.QUEUED
        and job.job_type == JobType.SERIES_METADATA_SYNC
        and job.sync_fields.get("sync_scope") != "overviews"
    ):
        return ["pause", "cancel"]
    if job.is_cancellable or job.state == JobState.PAUSING:
        return ["cancel"]
    return []


def job_url(job: UtilityJob) -> str:
    tab = "history" if job.is_terminal else "queue"
    key = quote(job.id, safe="")
    return f"/utilities?tab={tab}&job_id={key}#utility-job-{key}"


def result_url(job: UtilityJob) -> str | None:
    if analysis := saved_analysis(job):
        return analysis.result_path.format(job_id=quote(job.id, safe=""))
    if job.job_type == JobType.METADATA_ENRICHMENT:
        return f"/utilities/enrich-metadata/jobs/{quote(job.id, safe='')}"
    if job.job_type == JobType.FILE_METADATA:
        try:
            config = json.loads(job.config or "{}")
        except ValueError:
            return None
        if isinstance(config, dict) and config.get("library_sync"):
            preview = config.get("preview_id")
            if isinstance(preview, str) and re.fullmatch("[0-9a-f]{32}", preview):
                return f"/utilities/synchronize-metadata?run={preview}&result=applied"
    if job.job_type == JobType.SERIES_RESCAN:
        sid = json.loads(job.config).get("series_id")
        if type(sid) is int and sid > 0:
            return f"/series/{sid}?rescan={quote(job.id, safe='')}"
    return None


def requires_attention(job: UtilityJob) -> bool:
    """Only failures and explicit review requests outlive the notification grace period."""
    if job.state != JobState.COMPLETED:
        return job.state == JobState.FAILED
    if job.failed_items or (job.error_message or "").startswith("NEEDS_ATTENTION:"):
        return True
    if job.job_type in _REVIEW_JOBS:
        return bool(job.warning_count)
    if job.job_type == JobType.SERIES_METADATA_SYNC:
        info = json.loads(job.config)
        return bool(
            info.get("match_count")
            or info.get("failure_count")
            or info.get("requires_review")
            or info.get("locg_access")
            or (info.get("sidecars") or {}).get("blocked")
        )
    return False


def history_partial_clause() -> ColumnElement[bool]:
    return and_(
        UtilityJob.state == JobState.COMPLETED,
        (
            (func.coalesce(UtilityJob.failed_items, 0) > 0)
            | (
                UtilityJob.job_type.in_(_PARTIAL_ON_WARNING)
                & (func.coalesce(UtilityJob.warning_count, 0) > 0)
            )
            | (func.coalesce(UtilityJob.error_message, "").like("NEEDS_ATTENTION:%"))
        ),
    )


def history_status_key(job: UtilityJob) -> str:
    if job.state == JobState.COMPLETED and (
        (job.failed_items or 0) > 0
        or (job.job_type in _PARTIAL_ON_WARNING and job.warning_count)
        or bool(job.error_message and job.error_message.startswith("NEEDS_ATTENTION:"))
    ):
        return "partial"
    if job.state == JobState.COMPLETED:
        return "completed"
    if job.state == JobState.FAILED:
        return "failed"
    if job.state == JobState.CANCELLED:
        return "cancelled"
    if job.state == JobState.ROLLED_BACK:
        return "rolled_back"
    return str(job.state or "").lower()
