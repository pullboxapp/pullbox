"""Shared History outcomes, distinct from the worker lifecycle state."""

from sqlalchemy import ColumnElement, and_, func

from pullbox.models import JobState, JobType, UtilityJob


def history_partial_clause() -> ColumnElement[bool]:
    return and_(
        UtilityJob.state == JobState.COMPLETED,
        (
            (func.coalesce(UtilityJob.failed_items, 0) > 0)
            | (
                UtilityJob.job_type.in_((JobType.SERIES_METADATA_SYNC, JobType.FILE_METADATA))
                & (func.coalesce(UtilityJob.warning_count, 0) > 0)
            )
            | (func.coalesce(UtilityJob.error_message, "").like("NEEDS_ATTENTION:%"))
        ),
    )


def history_status_key(job: UtilityJob) -> str:
    if job.state == JobState.COMPLETED and (
        (job.failed_items or 0) > 0
        or (
            job.job_type in (JobType.SERIES_METADATA_SYNC, JobType.FILE_METADATA)
            and job.warning_count
        )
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
