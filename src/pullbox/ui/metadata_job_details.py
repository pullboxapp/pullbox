"""Read-only, paged exception details shared by Queue and History."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import ColumnElement, select

from pullbox.services import series_provider_sync
from pullbox.services.series_sync_diagnostics import clean
from pullbox.utilities.job_log_api import parse_job_log_extra
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJobItem, UtilityJobLog

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.utilities.models import UtilityJob

_PAGE_SIZE = 20


async def _item_exceptions(
    session: AsyncSession, job: UtilityJob, page: int
) -> dict[str, Any] | None:
    # Legacy file sync runs predate structured logs. Resolve only the target
    # recorded by this job, never the current series order or a newer run.
    exceptions: ColumnElement[bool] = UtilityJobItem.state.in_(
        (ItemState.FAILED, ItemState.ROLLBACK_FAILED)
    )
    if job.job_type in (JobType.MASS_CONVERT_PIPELINE, JobType.FILE_CONVERT):
        exceptions |= UtilityJobItem.state == ItemState.SKIPPED
    else:
        exceptions |= UtilityJobItem.warning_message.is_not(None)
    items = (
        await session.scalars(
            select(UtilityJobItem)
            .where(UtilityJobItem.job_id == job.id, exceptions)
            .order_by(UtilityJobItem.item_index, UtilityJobItem.id)
            .offset((page - 1) * _PAGE_SIZE)
            .limit(_PAGE_SIZE + 1)
        )
    ).all()
    if not items and (page != 1 or not job.error_message):
        return None
    config = parse_job_log_extra(job.config) if job.job_type == JobType.FILE_METADATA else {}
    plan = config.get("series_propagation")
    targets = plan.get("targets") if isinstance(plan, dict) else None
    rows: list[dict[str, Any]] = []
    for item in items[:_PAGE_SIZE]:
        details = parse_job_log_extra(item.after_state)
        prior = parse_job_log_extra(item.before_state)
        issue_id = details.get("issue_id") or prior.get("issue_id") or config.get("issue_id")
        reason = item.error_message or item.warning_message or details.get("reason")
        label = Path(item.file_path).name if item.file_path else f"Item {item.item_index + 1}"
        index = prior.get("target_index")
        if (
            item.operation == "series_propagation"
            and isinstance(targets, list)
            and (
                type(index) is int
                and 0 <= index < len(targets)
                and isinstance(targets[index], dict)
            )
        ):
            target = targets[index]
            issue_id = target.get("issue_id")
            label = target.get("label") or label
        rows.append(
            {
                "level": "ERROR"
                if item.state in (ItemState.FAILED, ItemState.ROLLBACK_FAILED)
                else "WARNING",
                "message": clean(f"{label}: {reason or 'Review the file before retrying.'}"),
                "fields": details.get("fields") or [],
                "issue_id": issue_id if type(issue_id) is int and issue_id > 0 else None,
            }
        )
    if not rows:
        rows.append({"message": clean(job.error_message or ""), "level": "ERROR"})
    return {
        "rows": rows,
        "run_id": job.id,
        "page": page,
        "more": len(items) > _PAGE_SIZE,
        "matches": False,
        "retry": False,
    }


async def metadata_exceptions(
    session: AsyncSession, job: UtilityJob, page: int = 1
) -> dict[str, Any] | None:
    if job.job_type in (JobType.MASS_CONVERT_PIPELINE, JobType.FILE_CONVERT):
        return await _item_exceptions(session, job, page)
    if job.job_type not in (JobType.SERIES_METADATA_SYNC, JobType.FILE_METADATA):
        if (
            job.failed_items
            or job.state == JobState.FAILED
            or (job.job_type == JobType.SERIES_RESCAN and job.warning_count)
        ):
            return await _item_exceptions(session, job, page)
        return None
    if not (job.warning_count or job.failed_items or job.state == JobState.FAILED):
        return None
    exception_logs = select(UtilityJobLog).where(
        UtilityJobLog.job_id == job.id,
        UtilityJobLog.level.in_(("ERROR", "WARNING")),
        UtilityJobLog.extra.contains('"error_code"'),
    )
    logs = (
        await session.scalars(
            exception_logs.order_by(UtilityJobLog.id)
            .offset((page - 1) * _PAGE_SIZE)
            .limit(_PAGE_SIZE + 1)
        )
    ).all()
    # Do not switch sources when navigating past the end of a log.
    if (
        not logs
        and job.job_type == JobType.FILE_METADATA
        and (page == 1 or not await session.scalar(select(exception_logs.exists())))
    ):
        return await _item_exceptions(session, job, page)
    rows: list[dict[str, Any]] = []
    for log in logs[:_PAGE_SIZE]:
        info = parse_job_log_extra(log.extra)
        issue_id = info.get("issue_id")
        message = log.message
        if info.get("phase") == "files" and info.get("reason"):
            number = str(info.get("issue_number") or "").lstrip("#")
            prefix = f"#{number}" if number else "Comic file"
            message = f"{prefix}: {info['reason']}"
        rows.append(
            {
                "message": message,
                "level": log.level,
                "fields": info.get("fields") or [],
                "issue_id": issue_id if type(issue_id) is int and issue_id > 0 else None,
                "settings": info.get("action") == "settings",
                "series_id": info.get("series_id") if type(info.get("series_id")) is int else None,
            }
        )

    sid = job.sync_fields.get("series_id")
    matches = retry = False
    more = len(logs) > _PAGE_SIZE
    if isinstance(sid, int) and job.is_terminal and not job.sync_fields.get("sync_scope"):
        # A new refresh replaces the checkpoint. Never borrow its actions or
        # explanation for an older run, even if the series ID is the same.
        snapshot = await series_provider_sync.history_status(session, sid, job.id)
        if snapshot:
            recorded, live = snapshot
            matches = live.phase == "finished" and bool(live.matches)
            retry = live.phase == "finished" and live.can_retry
            if not logs and not recorded.retrying and "failure_count" not in json.loads(job.config):
                legacy = [
                    {
                        "message": clean(notice),
                        "level": "ERROR" if recorded.phase == "failed" else "WARNING",
                        "series_id": sid,
                    }
                    for notice in recorded.notices
                ]
                legacy.extend(
                    {
                        "message": clean(f"#{item.number} · {item.provider}: {item.message}"),
                        "level": "WARNING",
                        "issue_id": item.issue_id,
                    }
                    for item in recorded.failures
                )
                rows = legacy[(page - 1) * _PAGE_SIZE : page * _PAGE_SIZE]
                more = len(legacy) > page * _PAGE_SIZE
    if not rows and page == 1 and job.job_type == JobType.SERIES_METADATA_SYNC:
        summary = job.error_message or job.sync_fields.get("status_message")
        if summary:
            rows.append(
                {
                    "message": clean(str(summary)),
                    "level": "ERROR" if job.state == JobState.FAILED else "WARNING",
                    "series_id": sid,
                }
            )
    return {
        "rows": rows,
        "series_id": sid,
        "run_id": job.id,
        "matches": matches,
        "retry": retry,
        "page": page,
        "more": more,
    }
