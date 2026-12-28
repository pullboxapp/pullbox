"""Read-only, paged exception details shared by Queue and History."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from pullbox.services import series_provider_sync
from pullbox.services.series_sync_diagnostics import clean
from pullbox.utilities.job_log_api import parse_job_log_extra
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJobItem, UtilityJobLog

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.utilities.models import UtilityJob

_PAGE_SIZE = 20


async def _conversion_exceptions(
    session: AsyncSession, job: UtilityJob, page: int
) -> dict[str, Any] | None:
    # Item results survive log filtering and include receipt recovery after restart.
    items = (
        await session.scalars(
            select(UtilityJobItem)
            .where(
                UtilityJobItem.job_id == job.id,
                UtilityJobItem.state.in_((ItemState.FAILED, ItemState.SKIPPED)),
            )
            .order_by(UtilityJobItem.item_index, UtilityJobItem.id)
            .offset((page - 1) * _PAGE_SIZE)
            .limit(_PAGE_SIZE + 1)
        )
    ).all()
    if not items and not job.error_message:
        return None
    rows: list[dict[str, Any]] = []
    for item in items[:_PAGE_SIZE]:
        details = parse_job_log_extra(item.after_state)
        issue_id = details.get("issue_id") or parse_job_log_extra(item.before_state).get("issue_id")
        reason = item.error_message or item.warning_message or details.get("reason")
        label = Path(item.file_path).name if item.file_path else "Comic file"
        rows.append(
            {
                "level": "ERROR" if item.state == ItemState.FAILED else "WARNING",
                "message": f"{label}: {reason or 'Review the file before retrying.'}",
                "fields": details.get("fields") or [],
                "issue_id": issue_id if type(issue_id) is int and issue_id > 0 else None,
            }
        )
    if not rows:
        rows.append({"message": job.error_message, "level": "ERROR"})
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
        return await _conversion_exceptions(session, job, page)
    if job.job_type not in (JobType.SERIES_METADATA_SYNC, JobType.FILE_METADATA):
        return None
    if job.sync_fields.get("sync_scope") or not (
        job.warning_count or job.failed_items or job.state == JobState.FAILED
    ):
        return None
    logs = (
        await session.scalars(
            select(UtilityJobLog)
            .where(
                UtilityJobLog.job_id == job.id,
                UtilityJobLog.level.in_(("ERROR", "WARNING")),
                UtilityJobLog.extra.contains('"error_code"'),
            )
            .order_by(UtilityJobLog.id)
            .offset((page - 1) * _PAGE_SIZE)
            .limit(_PAGE_SIZE + 1)
        )
    ).all()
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
    if isinstance(sid, int) and job.is_terminal:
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
    return {
        "rows": rows,
        "series_id": sid,
        "run_id": job.id,
        "matches": matches,
        "retry": retry,
        "page": page,
        "more": more,
    }
