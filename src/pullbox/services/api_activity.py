"""Bounded, allowlisted projections for API clients, not the operator's raw job data."""

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.api_keys import ApiScope
from pullbox.core.scheduler_history import run_history
from pullbox.models.operation_progress import (
    OperationProgress,
    OperationProgressState,
    OperationProgressType,
)
from pullbox.schemas.api_activity import ActivityItem, HistoryPage, JobSnapshot, ScheduledResult
from pullbox.schemas.api_metadata import ControlAction, Workflow
from pullbox.services.api_workflows import owned_workflows
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.operation_progress import work_elapsed_ms
from pullbox.services.scheduled_activity import SWEEPS
from pullbox.utilities.job_outcomes import history_status_key, job_controls
from pullbox.utilities.models import JobState, JobType, UtilityJob

type Spacing = Callable[[str], datetime | None]
_UNITS = {
    "bytes",
    "files",
    "percent",
    "items",
    "images",
    "issues",
    "series",
    "updates",
    "overviews",
    "jobs",
    "folders",
    "creators",
    "characters",
}
_PROVIDERS = {
    "Metron",
    "Comic Vine API",
    "Comic Vine",
    "LOCG",
    "GCD",
    "GCD API",
    "GCD Local",
    "Comic Vine Local",
}
_ACTIONS: tuple[ControlAction, ...] = ("pause", "resume", "cancel")


def _date(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _elapsed(op: OperationProgress) -> float | None:
    ms = work_elapsed_ms(op, datetime.now(UTC))
    return ms / 1000 if ms is not None else None


def controls(job: UtilityJob, key: ApiPrincipal, workflow: Workflow | None) -> list[ControlAction]:
    if not workflow or ApiScope.METADATA not in key.scopes or ApiScope.READ not in key.scopes:
        return []
    if workflow == "synchronize" and ApiScope.LIBRARY not in key.scopes:
        return []
    if (job.error_message or "").startswith("Held after database restore"):
        return []
    allowed = job_controls(job)
    return [action for action in _ACTIONS if action in allowed]


def _series_wait(snapshot: JobSnapshot, job: UtilityJob, spacing: Spacing | None) -> None:
    try:
        data = json.loads(job.config)
    except ValueError:
        return
    if not isinstance(data, dict):
        return
    sid = data.get("series_id")
    if type(sid) is int and sid > 0:
        snapshot.series_id = sid
    if job.state not in (JobState.RUNNING, JobState.QUEUED):
        return
    snapshot.resume_at = _date(data.get("resume_at"))
    provider = data.get("wait_provider")
    if provider == "ComicVine API":
        provider = "Comic Vine API"
    if isinstance(provider, str) and provider in _PROVIDERS:
        snapshot.wait_provider = provider
    if job.state == JobState.RUNNING and spacing and (until := spacing(job.id)) is not None:
        snapshot.resume_at = until
        snapshot.wait_provider = "LOCG"


async def snapshots(
    db: AsyncSession,
    key: ApiPrincipal,
    jobs: list[UtilityJob],
    spacing: Spacing | None,
    *,
    operations: list[OperationProgress] | None = None,
) -> list[JobSnapshot]:
    if not jobs:
        return []
    if operations is None:
        operations = list(
            await db.scalars(
                select(OperationProgress).where(
                    OperationProgress.operation_type == OperationProgressType.UTILITY,
                    OperationProgress.operation_key.in_([job.id for job in jobs]),
                )
            )
        )
    progress = {
        op.operation_key: op
        for op in operations
        if op.operation_type == OperationProgressType.UTILITY
    }
    owned = (
        await owned_workflows(db, key, [job for job in jobs if not job.is_terminal])
        if ApiScope.METADATA in key.scopes
        else {}
    )
    results = []
    for job in jobs:
        workflow = owned.get(job.id)
        op = progress.get(job.id)
        row = JobSnapshot(
            id=job.id,
            job_type=JobType(job.job_type),
            state=JobState(job.state),
            queue_position=job.queue_position,
            outcome=history_status_key(job),
            total_items=job.total_items,
            processed_items=job.processed_items,
            completed_items=job.completed_items or 0,
            failed_items=job.failed_items or 0,
            skipped_items=job.skipped_items or 0,
            warning_count=job.warning_count or 0,
            progress_pct=job.progress_pct if job.total_items else None,
            created_at=_date(job.created_at),
            started_at=_date(job.started_at),
            completed_at=_date(job.completed_at),
            workflow=workflow,
            controls=controls(job, key, workflow),
            restore_hold=(job.error_message or "").startswith("Held after database restore"),
            elapsed_seconds=_elapsed(op) if op else None,
            eta_seconds=op.eta_seconds if op and job.state == JobState.RUNNING else None,
        )
        if job.job_type == JobType.SERIES_METADATA_SYNC:
            _series_wait(row, job, spacing)
        results.append(row)
    return results


def activity_item(op: OperationProgress, jobs: dict[str, JobSnapshot]) -> ActivityItem:
    utility = op.operation_type == OperationProgressType.UTILITY
    job = jobs.get(op.operation_key) if utility else None
    task = (
        op.detail_snapshot.get("task_id") if utility and op.group_key == "scheduled_sweep" else None
    )
    record = None
    if not utility and re.fullmatch(r"[1-9][0-9]{0,18}", op.operation_key):
        record = int(op.operation_key)
    return ActivityItem(
        id=op.id,
        operation_type=op.operation_type,
        state=op.state,
        record_id=record,
        task_id=task if isinstance(task, str) and task in SWEEPS else None,
        job=job,
        revision=op.revision,
        attention_required=op.attention_required and op.acknowledged_at is None,
        current=op.overall_current,
        total=op.overall_total,
        percent=op.overall_percent,
        unit=op.overall_unit if op.overall_unit in _UNITS else None,
        started_at=op.started_at,
        completed_at=op.completed_at,
        updated_at=op.updated_at,
        elapsed_seconds=job.elapsed_seconds if job else _elapsed(op),
        eta_seconds=op.eta_seconds if op.state == OperationProgressState.RUNNING else None,
        resume_at=job.resume_at if job else _date(op.detail_snapshot.get("resume_at")),
    )


async def feed_items(
    db: AsyncSession,
    key: ApiPrincipal,
    operations: list[OperationProgress],
    spacing: Spacing | None,
) -> list[ActivityItem]:
    ids = [
        op.operation_key for op in operations if op.operation_type == OperationProgressType.UTILITY
    ]
    jobs = list(await db.scalars(select(UtilityJob).where(UtilityJob.id.in_(ids)))) if ids else []
    rows = await snapshots(db, key, jobs, spacing, operations=operations)
    by_id = {row.id: row for row in rows}
    return [activity_item(op, by_id) for op in operations]


async def scheduled_results(db: AsyncSession, page: HistoryPage) -> list[ScheduledResult]:
    if page.offset or page.job_type:
        return []
    results = []
    for task, runs in (await run_history(db, list(SWEEPS))).items():
        for run in runs:
            outcome = "partial" if run.status == "review" else run.status
            if outcome not in {"completed", "partial", "failed", "cancelled", "deferred"} or (
                page.status and outcome != page.status
            ):
                continue
            results.append(
                ScheduledResult(
                    task_id=task,
                    completed_at=run.ended,
                    outcome=outcome,
                    duration_seconds=run.duration,
                )
            )
    return sorted(results, key=lambda row: row.completed_at.timestamp(), reverse=True)
