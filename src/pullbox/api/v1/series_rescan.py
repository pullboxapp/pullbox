"""Start and inspect a saved per-series filesystem reconciliation."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON, Text, cast, func, or_, select, type_coerce, update

from pullbox.api.deps import AuthenticatedUser, DbSession, InteractiveOperatorUser  # noqa: TC001
from pullbox.core.exceptions import NotFoundError, ValidationError
from pullbox.models.series import Series
from pullbox.services.rescan_size import STALE
from pullbox.services.rescan_sync import follow_up_id
from pullbox.services.series_rescan import inspect_rescan_file
from pullbox.services.series_rescan_registration import apply_rescan_match
from pullbox.utilities.executors.series_rescan import SeriesRescanExecutor
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem
from pullbox.utilities.router import _get_manager, _schedule_dispatch

router = APIRouter(prefix="/series", tags=["series"])
_ACTIVE = [
    JobState.QUEUED,
    JobState.RUNNING,
    JobState.PAUSING,
    JobState.PAUSED,
    JobState.CANCELLING,
]
# These columns store JSON in Text. PostgreSQL needs a JSON cast, while SQLite's
# CAST AS JSON would turn the document into a number rather than preserve it.
_JSON_DOCUMENT = JSON().with_variant(Text(), "sqlite")


def _jobs(series_id: int) -> Any:
    return select(UtilityJob).where(
        UtilityJob.job_type == JobType.SERIES_RESCAN,
        type_coerce(cast(UtilityJob.config, _JSON_DOCUMENT), JSON)["series_id"].as_integer()
        == series_id,
    )


@router.post("/{series_id}/rescan", status_code=202)
async def start_series_rescan(
    series_id: int, session: DbSession, user: InteractiveOperatorUser
) -> dict[str, str]:
    """Queue one read-only scan, reusing an already-active rescan if present."""
    series = await session.get(Series, series_id)
    if series is None:
        raise NotFoundError("Series", series_id)
    if not series.path:
        raise ValidationError(
            "This series has no configured folder. Set its folder before rescanning."
        )
    await ensure_no_active_import_file_mutation(session)
    await session.execute(update(Series).where(Series.id == series_id).values(path=Series.path))
    active = await session.scalar(_jobs(series_id).where(UtilityJob.state.in_(_ACTIVE)).limit(1))
    if active is not None:
        return {"job_id": active.id, "state": active.state}
    manager = _get_manager()
    job = await manager.create_job(
        session,
        JobType.SERIES_RESCAN,
        f"Rescan: {series.title}",
        {"series_id": series_id},
        created_by=user.username,
    )
    await session.commit()
    _schedule_dispatch(manager)
    return {"job_id": job.id, "state": job.state}


class SizeDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    job_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    item_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    remember: bool


@router.post("/{series_id}/rescan/allow-size")
async def allow_rescan_size(
    series_id: int, body: SizeDecision, session: DbSession, user: InteractiveOperatorUser
) -> dict[str, str]:
    """Retry just one previously measured file; consume its review with the result."""
    latest = _jobs(series_id).order_by(UtilityJob.created_at.desc(), UtilityJob.id.desc()).limit(1)
    job = await session.scalar(latest)
    row = await session.get(UtilityJobItem, body.item_id)
    if (
        not job
        or job.id != body.job_id
        or job.state != JobState.COMPLETED
        or not row
        or row.job_id != job.id
        or row.operation != "rescan"
        or row.state != ItemState.COMPLETED
        or not row.file_path
    ):
        raise HTTPException(409, STALE)
    original = row.after_state
    state = json.loads(original or "{}")
    approval = state.get("size_review")
    if state.get("outcome") != "review" or not approval:
        raise HTTPException(409, STALE)
    try:
        context = await SeriesRescanExecutor().build_job_context(session, {"series_id": series_id})
    except (ValueError, ValidationError):
        raise HTTPException(409, STALE) from None
    record = next((f for f in context["files"] if f["id"] == approval["file_id"]), None)
    if not record or record["path"] != row.file_path:
        raise HTTPException(409, STALE)
    candidate = await asyncio.to_thread(
        inspect_rescan_file, Path(row.file_path), context, record, approval=approval
    )
    if not candidate.get("size_check"):
        raise HTTPException(409, STALE)
    outcome, reason = await apply_rescan_match(
        session, series_id, candidate, remember_size=body.remember
    )
    # A newer scan or a competing click invalidates the decision, including any
    # new receipt. Archive inspection above never holds this transaction's locks.
    latest_job = await session.scalar(
        latest.with_for_update().execution_options(populate_existing=True)
    )
    if not latest_job or latest_job.id != body.job_id or latest_job.state != JobState.COMPLETED:
        raise HTTPException(409, STALE)
    updated = await session.scalar(
        update(UtilityJobItem)
        .where(
            UtilityJobItem.id == body.item_id,
            UtilityJobItem.job_id == body.job_id,
            UtilityJobItem.after_state == original,
            UtilityJobItem.state == ItemState.COMPLETED,
        )
        .values(
            after_state=json.dumps(
                {
                    "outcome": outcome,
                    "reason": reason,
                    "size_remembered": body.remember and outcome == "unchanged",
                }
            )
        )
        .returning(UtilityJobItem.id)
    )
    if updated is None:
        raise HTTPException(409, STALE)
    if outcome == "unchanged" and latest_job.warning_count:
        latest_job.warning_count -= 1
    await session.commit()
    return {"outcome": outcome, "reason": reason}


@router.get("/{series_id}/rescan")
async def series_rescan_report(
    series_id: int,
    session: DbSession,
    user: AuthenticatedUser,
    job_id: str | None = None,
    page: int = Query(1, ge=1),
) -> dict[str, Any]:
    """Return the latest (or requested) report, with bounded exception pages."""
    query = _jobs(series_id)
    if job_id:
        query = query.where(UtilityJob.id == job_id)
    job = await session.scalar(
        query.order_by(UtilityJob.created_at.desc(), UtilityJob.id.desc()).limit(1)
    )
    if job is None:
        return {"job": None, "items": [], "counts": {}, "page": page, "pages": 0}
    outcome = type_coerce(cast(UtilityJobItem.after_state, _JSON_DOCUMENT), JSON)[
        "outcome"
    ].as_string()
    sync_target = type_coerce(cast(UtilityJobItem.after_state, _JSON_DOCUMENT), JSON)[
        "sync_target"
    ]["file_id"].as_integer()
    totals = (
        await session.execute(
            select(outcome, func.count(), func.count(sync_target))
            .where(UtilityJobItem.job_id == job.id)
            .group_by(outcome)
        )
    ).all()
    counts = {str(label): count for label, count, _ in totals if label is not None}
    sync_count = sum(count for _, _, count in totals)
    sync = None
    if sync_count and job.state == JobState.COMPLETED:
        child = await session.get(UtilityJob, follow_up_id(job.id))
        if child:
            sync = {
                "id": child.id,
                "state": child.state,
                "active": child.state in _ACTIVE,
                "total": sync_count,
                "attention": (child.failed_items or 0) + (child.skipped_items or 0),
            }
    review = or_(outcome == "review", UtilityJobItem.state == "FAILED")
    total = int(
        await session.scalar(
            select(func.count())
            .select_from(UtilityJobItem)
            .where(UtilityJobItem.job_id == job.id, review)
        )
        or 0
    )
    rows = (
        await session.scalars(
            select(UtilityJobItem)
            .where(UtilityJobItem.job_id == job.id, review)
            .order_by(UtilityJobItem.item_index)
            .offset((page - 1) * 25)
            .limit(25)
        )
    ).all()
    if total:
        counts["review"] = total
    return {
        "job": {
            "id": job.id,
            "state": job.state,
            "active": job.state in _ACTIVE,
            "percent": 100
            if job.state == JobState.COMPLETED
            else job.progress_pct
            if job.total_items is not None
            else None,
            "error": job.error_message,
            "total": job.total_items,
        },
        "counts": counts,
        "sync": sync,
        "page": page,
        "pages": (total + 24) // 25,
        "items": [
            {
                "id": row.id,
                "path": row.file_path,
                "reason": row.error_message or state.get("reason", "Review required."),
                "checksum_review": state.get("checksum_review") is True,
                "issue_id": state.get("issue_id"),
                "retry_later": state.get("retry_later") is True,
                "size_review": {
                    key: state["size_review"][key]
                    for key in ("limit_bytes", "expanded_bytes", "sync_only")
                }
                if state.get("size_review")
                else None,
            }
            for row in rows
            for state in [json.loads(row.after_state or "{}")]
        ],
    }
