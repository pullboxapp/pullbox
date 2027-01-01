"""Utility API endpoints — job CRUD, controls, queue status, and SSE stream."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

import structlog
from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy import func as sa_func
from sqlalchemy import select

from pullbox.api.deps import DbSession, InteractiveOperatorUser  # noqa: TC001
from pullbox.core.exceptions import NotFoundError, ValidationError
from pullbox.core.library_root_resolution import resolve_path_inside_roots
from pullbox.models.config import DEFAULT_SYSTEM_CONFIG, SystemConfig
from pullbox.models.library import LibraryRoot
from pullbox.services.database_optimization_service import DatabaseOptimizationService
from pullbox.services.health_helpers import _sqlite_database_path
from pullbox.services.library_trash_cleanup import cleanup_trash
from pullbox.utilities.file_convert_plan import plan_file_convert
from pullbox.utilities.history_cleanup import cleanup_scope, remove_history
from pullbox.utilities.import_guards import (
    ensure_no_active_import_file_mutation,
    ensure_utility_job_allowed_during_import,
)
from pullbox.utilities.job_log_api import (
    build_job_logs_download_response,
    build_job_logs_response,
)
from pullbox.utilities.job_queue import JobQueueManager  # noqa: TC001
from pullbox.utilities.job_responses import (
    active_queue,
    job_detail_to_response,
    job_to_response,
    queue_stats,
)
from pullbox.utilities.models import (
    JobState,
    JobType,
    UtilityJob,
    UtilityJobItem,
)
from pullbox.utilities.preview_builders import (
    build_library_permissions_preview,
    build_mass_convert_preview,
    build_mass_rename_preview,
)
from pullbox.utilities.schemas import (
    ActiveQueueResponse,
    ConvertPreviewRequest,
    ConvertPreviewResponse,
    DBCheckPreviewFinding,
    DBCheckPreviewRequest,
    DBCheckPreviewResponse,
    JobCreateRequest,
    JobDetailResponse,
    JobItemResponse,
    JobListResponse,
    JobLogListResponse,
    JobResponse,
    LibraryPermissionsPreviewRequest,
    LibraryPermissionsPreviewResponse,
    MassConvertPreviewRequest,
    MassConvertPreviewResponse,
    MassRenamePreviewRequest,
    MassRenamePreviewResponse,
    QueueStatusResponse,
)
from pullbox.utilities.settings import (
    resolve_utility_directory,
)
from pullbox.utilities.sse import subscribe

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Sequence

    from pydantic import BaseModel

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/utilities", tags=["utilities"], include_in_schema=False)

# Module-level reference — set during app startup
_queue_manager: JobQueueManager | None = None
_background_tasks: set[asyncio.Task[None]] = set()


async def _resolve_enabled_library_scan_root(session: DbSession, raw_path: str) -> Path:
    """Resolve a requested utility scan root under enabled library roots."""
    roots = await _load_enabled_library_roots(session)
    try:
        return resolve_path_inside_roots(raw_path, roots, require_dir=True)
    except ValueError as exc:
        raise ValidationError(str(exc)) from None


async def _load_enabled_library_roots(session: DbSession) -> list[Path]:
    """Load enabled library roots for utility path validation."""
    roots_result = await session.execute(
        select(LibraryRoot.path).where(LibraryRoot.enabled.is_(True))
    )
    roots = [Path(row[0]) for row in roots_result.all() if row[0]]
    if not roots:
        raise ValidationError("No enabled library roots are available.")
    return roots


def set_queue_manager(mgr: JobQueueManager) -> None:
    """Set the module-level queue manager reference (called at startup)."""
    global _queue_manager
    _queue_manager = mgr


def _get_manager() -> JobQueueManager:
    if _queue_manager is None:
        raise RuntimeError("JobQueueManager not initialized")
    return _queue_manager


def _schedule_dispatch(mgr: JobQueueManager) -> None:
    """Check for runnable utility jobs after the current response completes."""

    async def _deferred_dispatch() -> None:
        try:
            await asyncio.sleep(0.1)
            await mgr.dispatch_next()
        except Exception:
            logger.exception("utility_dispatch_background_failed")

    task = asyncio.create_task(_deferred_dispatch())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _load_utility_config_values(
    session: DbSession,
    keys: Sequence[str],
) -> dict[str, str]:
    defaults = {key: DEFAULT_SYSTEM_CONFIG[key][0] for key in keys}
    result = await session.execute(select(SystemConfig).where(SystemConfig.key.in_(keys)))
    defaults.update({row.key: row.value for row in result.scalars().all()})
    return defaults


async def _resolve_utility_trash_context(session: DbSession) -> tuple[Path, int]:
    from pullbox.config import get_settings

    settings = get_settings()
    configs = await _load_utility_config_values(
        session,
        ["utility_trash_folder", "utility_trash_retention_days"],
    )
    trash_dir = resolve_utility_directory(
        db_value=configs.get("utility_trash_folder", ""),
        default_parent=settings.library_root,
        default_subdir=".trash",
        library_root=settings.library_root,
        data_dir=settings.data_dir,
    )
    retention_days = int(
        configs.get(
            "utility_trash_retention_days",
            DEFAULT_SYSTEM_CONFIG["utility_trash_retention_days"][0],
        )
    )
    return trash_dir, retention_days


async def _enforce_utility_trash_retention(session: DbSession) -> int:
    trash_dir, retention_days = await _resolve_utility_trash_context(session)
    # Setup only reads configuration/guards; finish it before per-entry maintenance.
    await session.commit()
    return (await cleanup_trash(session, trash_dir, retention_days=retention_days)).deleted_entries


# ── Job CRUD ───────────────────────────────────────────────────


@router.post("/jobs", response_model=JobResponse, status_code=201)
async def create_job(
    body: JobCreateRequest,
    _user: InteractiveOperatorUser,
    session: DbSession,
) -> JobResponse:
    """Submit a new utility job to the queue."""
    valid_types = {t.value for t in JobType}
    if {"preview_kind", "preview_owner", "preview_version", "library_sync"}.intersection(
        body.config
    ):
        raise ValidationError("Start the preview from the corresponding utility.")
    if body.job_type == JobType.SERIES_METADATA_SYNC:
        raise ValidationError("Link a provider or refresh metadata from the series page.")
    if body.job_type == JobType.METADATA_ENRICHMENT:
        raise ValidationError("Preview this series in Refresh library metadata before applying.")
    if body.job_type == JobType.STORY_ARC_CLEANUP:
        raise ValidationError("Review and confirm selected files on the Story Arc page.")
    projection = body.config.get("series_propagation")
    if (
        body.job_type == JobType.FILE_METADATA
        and isinstance(projection, dict)
        and (
            "size_approval" in projection
            or "sync_siblings" in projection
            or (
                isinstance(projection.get("targets"), list)
                and any(isinstance(t, dict) and "rescan_key" in t for t in projection["targets"])
            )
        )
    ):
        raise ValidationError(
            "Approve the individual comic in Review comic files on the series page."
        )
    if body.job_type not in valid_types:
        raise ValidationError(
            f"Invalid job_type: {body.job_type}. Valid types: {', '.join(sorted(valid_types))}"
        )

    mgr = _get_manager()

    if body.job_type == JobType.MASS_RENAME:
        items = body.config.get("items")
        if (
            not isinstance(items, list)
            or not items
            or any(
                not isinstance(row, dict)
                or not row.get("preview_key")
                or not isinstance(row.get("file_path"), str)
                or not row["file_path"].strip()
                or not isinstance(row.get("proposed_name"), str)
                for row in items
            )
            or len({row["file_path"] for row in items}) != len(items)
        ):
            raise ValidationError("Preview the rename again before starting this job.")

    # Run executor-level config validation if registered
    executor = mgr.get_executor(body.job_type)
    if executor:
        errors = executor.validate_config(body.config)
        if errors:
            raise ValidationError(f"Invalid config: {'; '.join(errors)}")

    if body.job_type == JobType.FILE_CONVERT and body.config.get("file_paths"):
        trash, _ = await _resolve_utility_trash_context(session)
        body.config["trash_folder"] = str(trash)
        plan = await plan_file_convert(session, body.config, verify_checksum=False)
        if (
            not plan.preview.preview_key
            or body.config.get("preview_key") != plan.preview.preview_key
        ):
            raise ValidationError("The selection changed. Refresh the conversion preview.")

    await ensure_utility_job_allowed_during_import(
        session,
        job_type=body.job_type,
        config=body.config,
    )
    changes = None
    if body.job_type == JobType.LIBRARY_PERMISSIONS:
        if body.config.get("run_mode") == "apply":
            from pullbox.utilities.permission_plan import approved_changes

            changes = await approved_changes(session, body.config)
    elif body.job_type != JobType.DB_CHECK_CLEANUP:
        await _enforce_utility_trash_retention(session)

    job = await mgr.create_job(
        session=session,
        job_type=body.job_type,
        display_name=body.display_name,
        config=body.config,
        created_by=_user.username,
    )

    if changes is not None:
        from pullbox.utilities.job_queue_items import build_generated_job_items

        session.add_all(build_generated_job_items(job_id=job.id, items_data=changes))
        job.total_items = len(changes)
        await session.flush()
    _schedule_dispatch(mgr)

    return job_to_response(job)


@router.post("/trash/empty")
async def empty_trash(
    _user: InteractiveOperatorUser,
    session: DbSession,
) -> dict[str, int | str]:
    """Delete all contents from the configured utility trash directory."""
    await ensure_no_active_import_file_mutation(session)
    trash_dir, _retention_days = await _resolve_utility_trash_context(session)
    trash_dir.mkdir(parents=True, exist_ok=True)
    await session.commit()
    result = await cleanup_trash(session, trash_dir)
    if result.retained_entries:
        return {
            "message": (
                "Trash cleanup finished. Protected or changed entries were kept; "
                "see the logs for details."
            ),
            "deleted_entries": result.deleted_entries,
            "retained_entries": result.retained_entries,
        }
    return {
        "message": "Trash emptied.",
        "deleted_entries": result.deleted_entries,
    }


@router.get("/jobs", response_model=JobListResponse)
async def list_jobs(
    _user: InteractiveOperatorUser,
    session: DbSession,
    state: str | None = Query(None, description="Filter by state"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> JobListResponse:
    """List utility jobs with optional state filter and pagination."""
    query = select(UtilityJob)
    count_query = select(sa_func.count()).select_from(UtilityJob)

    if state:
        state_upper = state.upper()
        valid_states = {s.value for s in JobState}
        if state_upper not in valid_states:
            raise ValidationError(
                f"Invalid state: {state}. Valid states: {', '.join(sorted(valid_states))}"
            )
        query = query.where(UtilityJob.state == state_upper)
        count_query = count_query.where(UtilityJob.state == state_upper)

    total = (await session.execute(count_query)).scalar_one()

    result = await session.execute(
        query.order_by(UtilityJob.created_at.desc()).limit(limit).offset(offset)
    )
    jobs = list(result.scalars().all())

    return JobListResponse(
        jobs=[job_to_response(j) for j in jobs],
        total=total,
    )


@router.get("/jobs/{job_id}", response_model=JobDetailResponse)
async def get_job(
    job_id: str,
    _user: InteractiveOperatorUser,
    session: DbSession,
) -> JobDetailResponse:
    """Get full details for a specific job."""
    job = await session.get(UtilityJob, job_id)
    if not job or (
        job.config
        and '"preview_owner"' in job.config
        and json.loads(job.config).get("preview_owner") != _user.id
    ):
        raise NotFoundError("UtilityJob", job_id)
    return job_detail_to_response(job)


HistoryConfirmation = Annotated[str | None, Header(alias="X-History-Confirmation")]


@router.get("/history/preview")
async def preview_history(
    _user: InteractiveOperatorUser,
    session: DbSession,
    job_id: str | None = None,
) -> dict[str, int | str]:
    """Count all pages without exposing job configuration or recovery data."""
    scope = await cleanup_scope(session, job_id)
    return {
        "selected": len(scope.ids),
        "protected": scope.protected,
        "reason": scope.reason,
        "confirmation": scope.confirmation(_user.id),
    }


@router.delete("/jobs/{job_id}", status_code=204)
async def delete_job(
    job_id: str,
    _user: InteractiveOperatorUser,
    session: DbSession,
    confirmation: HistoryConfirmation = None,
) -> None:
    """Only an explicit single-job confirmation can discard recovery information."""
    scope = await cleanup_scope(session, job_id, lock=True)
    if scope.reason and not confirmation:
        raise ValidationError(f"{scope.reason} Review and confirm discarding this record first.")
    if confirmation is not None:
        scope.confirmation(_user.id, confirmation)
    await remove_history(session, scope)


@router.delete("/history")
async def clear_history(
    _user: InteractiveOperatorUser,
    session: DbSession,
    confirmation: HistoryConfirmation = None,
) -> dict[str, int]:
    """Keep active and protected jobs, even for callers without a preview."""
    scope = await cleanup_scope(session, None, lock=True)
    if confirmation is not None:
        scope.confirmation(_user.id, confirmation)
    await remove_history(session, scope)
    return {"deleted": len(scope.ids)}


# ── Job Items & Logs ───────────────────────────────────────────


@router.get("/jobs/{job_id}/items", response_model=list[JobItemResponse])
async def get_job_items(
    job_id: str,
    _user: InteractiveOperatorUser,
    session: DbSession,
    state: str | None = Query(None, description="Filter by item state"),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> list[JobItemResponse]:
    """Get items for a job with optional state filter."""
    job = await session.get(UtilityJob, job_id)
    if not job:
        raise NotFoundError("UtilityJob", job_id)

    query = select(UtilityJobItem).where(UtilityJobItem.job_id == job_id)
    if state:
        query = query.where(UtilityJobItem.state == state.upper())
    query = query.order_by(UtilityJobItem.item_index).limit(limit).offset(offset)

    result = await session.execute(query)
    items = list(result.scalars().all())
    return [JobItemResponse.model_validate(item) for item in items]


@router.get("/jobs/{job_id}/logs", response_model=JobLogListResponse)
async def get_job_logs(
    job_id: str,
    _user: InteractiveOperatorUser,
    session: DbSession,
    level: str | None = Query(None, description="Filter by log level"),
    search: str | None = Query(None, description="Search log messages"),
    limit: int = Query(200, ge=1, le=2000),
    offset: int = Query(0, ge=0),
) -> JobLogListResponse:
    """Get log entries for a job with optional level/search filtering."""
    return await build_job_logs_response(
        session=session,
        job_id=job_id,
        level=level,
        search=search,
        limit=limit,
        offset=offset,
    )


@router.get("/jobs/{job_id}/logs/download")
async def download_job_logs(
    job_id: str,
    _user: InteractiveOperatorUser,
    session: DbSession,
    level: str | None = Query(None, description="Filter by log level"),
    search: str | None = Query(None, description="Search log messages"),
) -> Response:
    """Download filtered job log entries as a JSON attachment."""
    return await build_job_logs_download_response(
        session=session,
        job_id=job_id,
        level=level,
        search=search,
        job_to_response=job_to_response,
    )


# ── Job Controls ───────────────────────────────────────────────


async def _control_series_job(
    request: Request,
    session: DbSession,
    job_id: str,
    action: Literal["pause", "resume", "cancel"],
    *,
    rollback: bool = False,
) -> dict[str, str] | None:
    from pullbox.services.series_provider_sync import control

    job = await session.get(UtilityJob, job_id)
    if not job or job.job_type != JobType.SERIES_METADATA_SYNC:
        return None
    if rollback or job.is_terminal:
        raise ValidationError("Only active metadata jobs can be controlled, without rollback.")
    if job.sync_fields.get("sync_scope") == "overviews":
        worker = getattr(request.app.state, "locg_overviews", None)
        if worker is None:
            raise ValidationError("The LOCG Overview worker is unavailable.")
        await session.rollback()
        try:
            status = await worker.control(job_id, action)
        except ValueError as exc:
            raise ValidationError(str(exc)) from None
        return {"status": status, "job_id": job_id}
    if job.is_artwork_sync:
        artwork = getattr(request.app.state, "cover_queue", None)
        if artwork is None:
            raise ValidationError("The artwork worker is unavailable.")
        sid = int(job.sync_fields["series_id"])
        # The cover worker serializes changes in its own short transaction.
        await session.rollback()
        try:
            status = await artwork.control(sid, job_id, action)
        except ValueError as exc:
            raise ValidationError(str(exc)) from None
        return {"status": status, "job_id": job_id}
    queue = getattr(request.app.state, "series_sync", None)
    if queue is None:
        raise ValidationError("The series synchronization worker is unavailable.")
    try:
        await control(session, int(job.sync_fields["series_id"]), job_id, action)
        state = job.state.lower()
        await session.commit()
    except ValueError as exc:
        raise ValidationError(str(exc)) from None
    queue.changed.set()
    return {"status": state, "job_id": job_id}


@router.post("/jobs/{job_id}/pause", status_code=200)
async def pause_job(
    job_id: str,
    request: Request,
    _user: InteractiveOperatorUser,
    session: DbSession,
) -> dict[str, str]:
    """Pause a running job at the next batch boundary."""
    if result := await _control_series_job(request, session, job_id, "pause"):
        return result
    mgr = _get_manager()
    try:
        await mgr.pause_job(session, job_id)
    except ValueError as exc:
        raise ValidationError(str(exc)) from None
    return {"status": "pausing", "job_id": job_id}


@router.post("/jobs/{job_id}/resume", status_code=200)
async def resume_job(
    job_id: str,
    request: Request,
    _user: InteractiveOperatorUser,
    session: DbSession,
) -> dict[str, str]:
    """Resume a paused job."""
    if result := await _control_series_job(request, session, job_id, "resume"):
        return result
    mgr = _get_manager()
    try:
        await mgr.resume_job(session, job_id)
    except ValueError as exc:
        raise ValidationError(str(exc)) from None

    _schedule_dispatch(mgr)

    return {"status": "queued", "job_id": job_id}


@router.post("/jobs/{job_id}/cancel", status_code=200)
async def cancel_job(
    job_id: str,
    request: Request,
    _user: InteractiveOperatorUser,
    session: DbSession,
    rollback: bool = Query(False, description="Queue a rollback job after cancellation"),
) -> dict[str, str]:
    """Cancel a job. Optionally queue a rollback."""
    if result := await _control_series_job(request, session, job_id, "cancel", rollback=rollback):
        return result
    mgr = _get_manager()
    try:
        await mgr.cancel_job(session, job_id, rollback=rollback)
    except ValueError as exc:
        raise ValidationError(str(exc)) from None
    job = await session.get(UtilityJob, job_id)
    return {"status": str(job.state).lower() if job is not None else "cancelled", "job_id": job_id}


@router.post("/jobs/{job_id}/rollback", status_code=200)
async def rollback_job(
    job_id: str,
    _user: InteractiveOperatorUser,
    session: DbSession,
) -> dict[str, str]:
    """Queue a rollback child job for a completed or cancelled parent job."""
    mgr = _get_manager()
    try:
        await mgr.queue_rollback_job(session, job_id, created_by=_user.username)
    except ValueError as exc:
        raise ValidationError(str(exc)) from None

    _schedule_dispatch(mgr)

    return {"status": "queued", "job_id": job_id}


# ── Queue Status ───────────────────────────────────────────────


@router.get("/queue", response_model=QueueStatusResponse)
async def get_queue_status(
    _user: InteractiveOperatorUser,
    session: DbSession,
) -> QueueStatusResponse:
    """Get current queue status counts."""
    return await queue_stats(session)


@router.get("/queue/jobs", response_model=ActiveQueueResponse)
async def get_active_queue(
    request: Request, _user: InteractiveOperatorUser, session: DbSession
) -> ActiveQueueResponse:
    snapshot = await active_queue(session)
    worker = getattr(request.app.state, "series_sync", None)
    if worker is not None:
        for job in snapshot.jobs:
            if (
                job.job_type == JobType.SERIES_METADATA_SYNC
                and job.state == JobState.RUNNING
                and (until := worker.spacing_until(job.id))
            ):
                job.status_message = "Waiting for LOCG request spacing"
                job.resume_at = until.isoformat()
    return snapshot


# ── Converter Preview ──────────────────────────────────────────


@router.get("/previews/{kind}/{job_id}")
async def saved_utility_preview(
    kind: str,
    job_id: str,
    _user: InteractiveOperatorUser,
    session: DbSession,
    offset: int = Query(0, ge=0, le=2**31 - 1),
) -> Response:
    from pullbox.utilities.utility_previews import open_snapshot

    return await open_snapshot(session, _user.id, kind, job_id, offset)


async def _queue_preview(
    kind: str,
    body: BaseModel,
    user: InteractiveOperatorUser,
    session: DbSession,
) -> JSONResponse:
    from pullbox.utilities.utility_previews import PLANS

    manager = _get_manager()
    plan = PLANS[kind]
    job = await plan.enqueue(session, user.id, user.username, options=body.model_dump(mode="json"))
    key = job.id
    await session.commit()
    _schedule_dispatch(manager)
    return JSONResponse({"job_id": key}, status_code=202)


@router.post("/convert/preview", response_model=ConvertPreviewResponse)
async def convert_preview(
    body: ConvertPreviewRequest,
    _user: InteractiveOperatorUser,
    session: DbSession,
    prefer: Annotated[str, Header()] = "",
) -> ConvertPreviewResponse | JSONResponse:
    if prefer == "respond-async":
        return await _queue_preview("convert", body, _user, session)
    return await _build_file_preview(body, session)


async def _build_file_preview(
    body: ConvertPreviewRequest, session: DbSession
) -> ConvertPreviewResponse:
    """Preview files that would be converted without submitting a job."""
    from pullbox.utilities.executors.file_converter import FileConverterExecutor

    config = body.model_dump()
    errors = FileConverterExecutor().validate_config(config)
    if errors:
        raise ValidationError("; ".join(errors))
    trash, _ = await _resolve_utility_trash_context(session)
    config["trash_folder"] = str(trash)
    return (await plan_file_convert(session, config)).preview


@router.post("/mass-convert/preview", response_model=MassConvertPreviewResponse)
async def mass_convert_preview(
    body: MassConvertPreviewRequest,
    _user: InteractiveOperatorUser,
    session: DbSession,
    prefer: Annotated[str, Header()] = "",
) -> MassConvertPreviewResponse | JSONResponse:
    """Preview files that would be queued by the mass-convert workflow."""
    if prefer == "respond-async":
        return await _queue_preview("mass-convert", body, _user, session)
    return await build_mass_convert_preview(
        body,
        session=session,
        load_trash_context=_resolve_utility_trash_context,
    )


@router.post("/permissions/preview", response_model=LibraryPermissionsPreviewResponse)
async def library_permissions_preview(
    body: LibraryPermissionsPreviewRequest,
    _user: InteractiveOperatorUser,
    session: DbSession,
    prefer: Annotated[str, Header()] = "",
) -> LibraryPermissionsPreviewResponse | JSONResponse:
    """Preview recursive chmod scope before queueing the permissions job."""
    if prefer == "respond-async":
        return await _queue_preview("permissions", body, _user, session)
    return await build_library_permissions_preview(body, session=session)


@router.post("/rename/preview", response_model=MassRenamePreviewResponse)
async def mass_rename_preview(
    body: MassRenamePreviewRequest,
    _user: InteractiveOperatorUser,
    session: DbSession,
    prefer: Annotated[str, Header()] = "",
) -> MassRenamePreviewResponse | JSONResponse:
    """Preview proposed Mass Rename results using current naming settings."""
    if prefer == "respond-async":
        return await _queue_preview("rename", body, _user, session)
    return await build_mass_rename_preview(body, session=session)


@router.post("/db-check/preview", response_model=DBCheckPreviewResponse)
async def db_check_preview(
    body: DBCheckPreviewRequest,
    _user: InteractiveOperatorUser,
    session: DbSession,
    prefer: Annotated[str, Header()] = "",
) -> DBCheckPreviewResponse | JSONResponse:
    if prefer == "respond-async":
        return await _queue_preview("db-check", body, _user, session)
    return await _build_db_preview(body, session)


async def _build_db_preview(
    body: DBCheckPreviewRequest, session: DbSession
) -> DBCheckPreviewResponse:
    """Preview DB cleanup findings before the execute step is queued."""
    from pullbox.utilities.db_check_plan import plan
    from pullbox.utilities.executors.db_check_cleanup import DBCheckCleanupExecutor

    errors = DBCheckCleanupExecutor().validate_config({"checks": body.checks})
    if errors:
        raise ValidationError(f"Invalid config: {'; '.join(errors)}")
    checks = list(dict.fromkeys(body.checks))
    if any(check in checks for check in ("stale", "reindex")) and not body.library_root:
        raise ValidationError(
            "library_root is required to check untracked files or refresh file details."
        )
    if body.library_root and set(checks) - {"optimize", "relationships"}:
        await _resolve_enabled_library_scan_root(session, body.library_root)
    findings = await plan(session, checks, body.library_root or "", {})

    if "optimize" in checks:
        db_path = _sqlite_database_path(session)
        if db_path is None:
            raise ValidationError(
                "Database optimization is only available for file-backed SQLite databases."
            )
        preview = await asyncio.to_thread(DatabaseOptimizationService(db_path).preview)
        findings.append(
            DBCheckPreviewFinding(
                finding_id="optimize-database",
                check_type="optimize",
                record_id=None,
                record_type="database",
                description=(
                    f"Reclaim about {preview.reclaimable_bytes / (1024 * 1024):.1f} MB "
                    f"from {preview.free_pages:,} SQLite free pages."
                ),
                suggested_action="optimize",
                allowed_actions=["optimize", "skip"],
                context={
                    "reclaimable_bytes": preview.reclaimable_bytes,
                    "required_free_bytes": preview.required_free_bytes,
                    "available_free_bytes": preview.available_free_bytes,
                    "integrity_result": preview.integrity_result,
                },
            )
        )

    return DBCheckPreviewResponse(
        checks=checks,
        finding_count=len(findings),
        findings=findings,
    )


# ── SSE Stream ─────────────────────────────────────────────────


@router.get("/jobs/{job_id}/stream")
async def job_event_stream(
    job_id: str,
    _user: InteractiveOperatorUser,
) -> StreamingResponse:
    """SSE stream for real-time progress of a specific utility job."""

    async def event_generator() -> AsyncGenerator[str, None]:
        async with subscribe(f"utility:{job_id}") as queue:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    if event is None:
                        break
                    yield event.format_sse()
                except TimeoutError:
                    yield "event: heartbeat\ndata: {}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ── Helpers ────────────────────────────────────────────────────
