"""Bounded History troubleshooting evidence, without job plans or recovery payloads."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import defer

from pullbox.models import (
    ItemState,
    JobState,
    JobType,
    UtilityJob,
    UtilityJobItem,
    UtilityJobLog,
)
from pullbox.services.diagnostic_log_collector import diagnostic_fields
from pullbox.utilities.job_outcomes import history_partial_clause, history_status_key

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

JOB_LIMITS = {
    "recent": 50,
    "failed": 100,
    "partial": 100,
    "other_exceptions": 50,
    "per_metadata_type": 10,
    "items": 500,
    "logs": 1000,
}
_METADATA_TYPES = (JobType.METADATA_ENRICHMENT, JobType.SERIES_METADATA_SYNC, JobType.FILE_METADATA)
_ALERT_LEVELS = ("ERROR", "WARNING", "CRITICAL")


def _exception_item() -> ColumnElement[bool]:
    return (
        UtilityJobItem.state.in_((ItemState.FAILED, ItemState.ROLLBACK_FAILED))
        | UtilityJobItem.error_message.is_not(None)
        | UtilityJobItem.warning_message.is_not(None)
    )


async def collect_utility_jobs(session: AsyncSession) -> list[dict[str, object]]:
    """Sample recent, failed/partial, and per-workflow jobs independently."""
    recent = (
        select(UtilityJob)
        .options(defer(UtilityJob.config))
        .order_by(UtilityJob.created_at.desc().nullslast(), UtilityJob.id.desc())
    )
    exceptions = (
        select(UtilityJobItem.job_id)
        .where(_exception_item())
        .union_all(select(UtilityJobLog.job_id).where(UtilityJobLog.level.in_(_ALERT_LEVELS)))
    )
    statements = [
        recent.limit(JOB_LIMITS["recent"]),
        recent.where(UtilityJob.state == JobState.FAILED).limit(JOB_LIMITS["failed"]),
        recent.where(history_partial_clause()).limit(JOB_LIMITS["partial"]),
        recent.where(
            UtilityJob.id.in_(exceptions),
            UtilityJob.state != JobState.FAILED,
            ~history_partial_clause(),
        ).limit(JOB_LIMITS["other_exceptions"]),
        *(
            recent.where(UtilityJob.job_type == kind).limit(JOB_LIMITS["per_metadata_type"])
            for kind in _METADATA_TYPES
        ),
    ]
    jobs: dict[str, UtilityJob] = {}
    for statement in statements:
        jobs.update((job.id, job) for job in await session.scalars(statement))
    return [
        {
            "id": j.id,
            "job_type": str(j.job_type),
            "display_name": j.display_name,
            "state": str(j.state),
            "outcome": history_status_key(j),
            "total_items": j.total_items,
            "completed_items": j.completed_items,
            "failed_items": j.failed_items,
            "skipped_items": j.skipped_items,
            "warning_count": j.warning_count,
            "queue_position": j.queue_position,
            "created_at": j.created_at,
            "started_at": j.started_at,
            "completed_at": j.completed_at,
            "error_message": j.error_message,
            "parent_job_id": j.parent_job_id,
        }
        for j in jobs.values()
    ]


def parse_utility_log_extra(raw_extra: str | None) -> dict[str, object]:
    if not raw_extra:
        return {}
    try:
        return diagnostic_fields(json.loads(raw_extra))
    except (ValueError, RecursionError):
        return {}


def _record_ids(record: object) -> dict[str, int]:
    if not isinstance(record, dict):
        return {}
    return {
        k: v
        for k, v in record.items()
        if k in {"issue_id", "series_id", "file_id", "library_file_id", "story_arc_id"}
        and type(v) is int
        and v > 0
    }


async def _metadata_context(
    session: AsyncSession, jobs: list[dict[str, object]]
) -> dict[str, list[dict[str, int]]]:
    """Legacy failures reference a target index, not the issue. Keep only its IDs."""
    by_id = {str(job["id"]): job for job in jobs if job["job_type"] in _METADATA_TYPES}
    targets: dict[str, list[dict[str, int]]] = {}
    if not by_id:
        return targets
    statement = (
        select(UtilityJob.id, UtilityJob.config)
        .where(UtilityJob.id.in_(by_id), func.length(UtilityJob.config) <= 262144)
        .execution_options(yield_per=10)
    )
    async for job_id, raw in await session.stream(statement):
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if not isinstance(data, dict):
            continue
        plan = data.get("series_propagation")
        job = by_id[job_id]
        job.update(_record_ids(data))
        if isinstance(plan, dict):
            job.update(_record_ids(plan))
            if isinstance(plan.get("targets"), list):
                targets[job_id] = [_record_ids(entry) for entry in plan["targets"]]
        if job["job_type"] == JobType.SERIES_METADATA_SYNC:
            for key in ("phase", "resume_at", "wait_reason", "wait_provider"):
                if isinstance(data.get(key), str):
                    job[key] = data[key]
    return targets


async def collect_utility_job_items(
    session: AsyncSession, jobs: list[dict[str, object]]
) -> list[dict[str, object]]:
    """Older failures may have no corresponding error log."""
    targets = await _metadata_context(session, jobs)
    by_id = {str(job["id"]): _record_ids(job) for job in jobs}
    item = UtilityJobItem
    statement = (
        select(
            item.id,
            item.job_id,
            item.item_index,
            item.operation,
            item.state,
            item.started_at,
            item.completed_at,
            item.duration_ms,
            item.error_message,
            item.warning_message,
            func.substr(item.before_state, 1, 32768).label("prior"),
            func.substr(item.after_state, 1, 32768).label("result"),
        )
        .where(
            item.job_id.in_(by_id),
            _exception_item(),
        )
        .order_by(item.completed_at.desc().nullslast(), item.id.desc())
        .limit(JOB_LIMITS["items"])
    )
    rows = []
    for row in (await session.execute(statement)).mappings():
        record = dict(row)
        prior = parse_utility_log_extra(record.pop("prior"))
        context = prior | parse_utility_log_extra(record.pop("result"))
        record.update(by_id[row["job_id"]])
        index = prior.get("target_index")
        entries = targets.get(row["job_id"], [])
        if (
            type(index) is int
            and 0 <= index < len(entries)
            and row["operation"] == "series_propagation"
        ):
            record.update(entries[index])
        record.update(_record_ids(context))
        for field in (
            "provider",
            "error_code",
            "action",
            "retryable",
            "phase",
            "field",
            "library_saved",
            "outcome",
        ):
            if field in context:
                record[field] = context[field]
        rows.append(record)
    return rows


async def collect_utility_job_logs(
    session: AsyncSession, job_ids: list[str]
) -> list[dict[str, object]]:
    """Prefer warnings and failures when a large job fills the log window."""
    log = UtilityJobLog
    statement = (
        select(
            log.id,
            log.job_id,
            log.item_id,
            log.timestamp,
            log.level,
            log.message,
            func.substr(log.extra, 1, 16384).label("extra"),
        )
        .where(log.job_id.in_(job_ids))
        .order_by(log.level.in_(_ALERT_LEVELS).desc(), log.id.desc())
        .limit(JOB_LIMITS["logs"])
    )
    return [
        {**row, "extra": parse_utility_log_extra(row["extra"])}
        for row in (await session.execute(statement)).mappings()
    ]
