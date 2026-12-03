"""Background runner and live progress state for manual issue imports."""

from __future__ import annotations

import asyncio
import threading
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import structlog

from pullbox.core.file_safety import classify_resource_safety_exception
from pullbox.core.library_import_review import ImportTargetReviewError
from pullbox.database import get_session_factory
from pullbox.schemas.issue import ManualFileImportProgressResponse, ManualFileImportRequest
from pullbox.services.import_job_execution import calculate_import_file_progress_pct
from pullbox.services.issue_import_service import (
    ManualIssueImportError,
    ManualMoveRequiresCopyError,
    execute_manual_issue_import,
    prepare_manual_issue_import,
)
from pullbox.services.manual_import_identity import ManualIssueIdentityConflictError

logger = structlog.get_logger(__name__)

_issue_import_states: dict[int, ManualFileImportProgressResponse] = {}
_issue_import_tasks: dict[int, asyncio.Task[Any]] = {}
_issue_import_cancel_requests: set[int] = set()
_issue_import_start_lock = asyncio.Lock()
_background_tasks: set[asyncio.Task[Any]] = set()


def get_issue_import_progress_state(
    issue_id: int,
) -> ManualFileImportProgressResponse | None:
    """Return the latest in-memory progress snapshot for one issue import."""
    return _issue_import_states.get(issue_id)


async def start_issue_import_run(
    issue_id: int,
    request: ManualFileImportRequest,
) -> ManualFileImportProgressResponse:
    """Start a background manual-import run unless one is already active."""
    async with _issue_import_start_lock:
        existing = _issue_import_states.get(issue_id)
        if existing is not None and existing.state == "running":
            return existing

        _issue_import_cancel_requests.discard(issue_id)
        initial = ManualFileImportProgressResponse(
            issue_id=issue_id,
            state="running",
            message="Preparing import...",
            current_file_name=Path(request.file_path).name or request.file_path,
            current_file_stage="preparing",
            current_file_progress_pct=0,
            file_index=1,
            total_files=1,
        )
        _issue_import_states[issue_id] = initial

        task = asyncio.create_task(_run_issue_import(issue_id, request.model_dump(mode="python")))
        _issue_import_tasks[issue_id] = task
        _background_tasks.add(task)

        def forget_finished_task(finished_task: asyncio.Task[Any]) -> None:
            _background_tasks.discard(finished_task)
            if _issue_import_tasks.get(issue_id) is finished_task:
                _issue_import_tasks.pop(issue_id, None)

        task.add_done_callback(forget_finished_task)
        return initial


async def cancel_issue_import_run(issue_id: int) -> ManualFileImportProgressResponse:
    """Cancel a running manual-import task and publish a terminal snapshot."""
    task: asyncio.Task[Any] | None = None
    async with _issue_import_start_lock:
        task = _issue_import_tasks.get(issue_id)
        if task is not None and not task.done():
            _issue_import_cancel_requests.add(issue_id)
            _set_issue_import_state(
                issue_id,
                state="running",
                message="Cancelling after the current safe file step...",
                error_message=None,
            )

    if task is not None and not task.done():
        with suppress(asyncio.CancelledError, Exception):
            await task

    current = _issue_import_states.get(issue_id)
    if current is not None and current.state != "running":
        await _queue_issue_import_progress(current)
        return current

    async with _issue_import_start_lock:
        terminal = _set_issue_import_state(
            issue_id,
            state="cancelled",
            message="Import cancelled.",
            error_message=None,
            current_file_stage=None,
            current_file_progress_current=None,
            current_file_progress_total=None,
            current_file_progress_pct=None,
            current_file_progress_unit=None,
        )
        await _queue_issue_import_progress(terminal)
        return terminal


def _set_issue_import_state(
    issue_id: int,
    **updates: Any,
) -> ManualFileImportProgressResponse:
    current = _issue_import_states.get(
        issue_id,
        ManualFileImportProgressResponse(issue_id=issue_id),
    )
    next_state = current.model_copy(update=updates)
    _issue_import_states[issue_id] = next_state
    return next_state


async def _queue_issue_import_progress(
    progress: ManualFileImportProgressResponse,
) -> None:
    from pullbox.services.operation_progress_dispatch import queue_operation_progress
    from pullbox.services.secondary_operation_progress import (
        build_issue_import_operation_update,
    )

    await queue_operation_progress(build_issue_import_operation_update(progress))


async def _run_issue_import(issue_id: int, request_payload: dict[str, Any]) -> None:
    session_factory = get_session_factory()
    request = ManualFileImportRequest.model_validate(request_payload)
    loop = asyncio.get_running_loop()
    loop_thread_id = threading.get_ident()

    async with session_factory() as session:
        try:
            prepared = await prepare_manual_issue_import(
                session,
                issue_id=issue_id,
                file_path=request.file_path,
                move_to_library=request.move_to_library,
            )
            progress_settings = {
                "move_to_library": True,
                "convert_to_preferred_format": bool(
                    prepared.ingest_policy.normalize_imported_archives_to_cbz
                ),
                "update_embedded_comicinfo_from_match": bool(
                    prepared.ingest_policy.update_embedded_comicinfo_from_match
                ),
            }
            progress_imp_file = SimpleNamespace(file_path=str(prepared.source_path))

            def apply_stage_progress(
                stage: str,
                current: int,
                total: int,
                unit: str,
            ) -> None:
                pct = calculate_import_file_progress_pct(
                    move_to_library=progress_settings["move_to_library"],
                    convert_to_preferred_format=progress_settings["convert_to_preferred_format"],
                    update_embedded_comicinfo_from_match=progress_settings[
                        "update_embedded_comicinfo_from_match"
                    ],
                    imp_file=progress_imp_file,
                    stage=stage,
                    current=current,
                    total=total,
                )
                _set_issue_import_state(
                    issue_id,
                    state="running",
                    message="Importing selected file...",
                    current_file_name=prepared.source_path.name,
                    current_file_stage=stage,
                    current_file_progress_current=current,
                    current_file_progress_total=total,
                    current_file_progress_pct=pct,
                    current_file_progress_unit=unit,
                    file_index=1,
                    total_files=1,
                )

            def emit_stage_progress(
                stage: str,
                current: int,
                total: int,
                unit: str,
            ) -> None:
                if threading.get_ident() == loop_thread_id:
                    apply_stage_progress(stage, current, total, unit)
                    return
                loop.call_soon_threadsafe(apply_stage_progress, stage, current, total, unit)

            _set_issue_import_state(
                issue_id,
                state="running",
                message="Preparing selected file...",
                current_file_name=prepared.source_path.name,
                current_file_stage="preparing",
                current_file_progress_current=0,
                current_file_progress_total=1,
                current_file_progress_pct=0,
                current_file_progress_unit="steps",
                file_index=1,
                total_files=1,
            )
            if issue_id in _issue_import_cancel_requests:
                _issue_import_cancel_requests.discard(issue_id)
                await session.rollback()
                cancelled = _set_issue_import_state(
                    issue_id,
                    state="cancelled",
                    message="Import cancelled.",
                    error_message=None,
                    current_file_stage=None,
                    current_file_progress_current=None,
                    current_file_progress_total=None,
                    current_file_progress_pct=None,
                    current_file_progress_unit=None,
                )
                await _queue_issue_import_progress(cancelled)
                return

            async def check_import_control() -> None:
                if issue_id in _issue_import_cancel_requests:
                    raise asyncio.CancelledError

            result = await execute_manual_issue_import(
                session,
                prepared,
                preserve_source=request.preserve_source,
                reviewed_target=request.reviewed_target,
                allow_resource_safety_exception=request.allow_resource_safety_exception,
                metadata_approval=request.metadata_approval,
                preparation_progress_callback=emit_stage_progress,
                transfer_progress_callback=lambda current, total: emit_stage_progress(
                    stage="transferring",
                    current=current,
                    total=total,
                    unit="bytes",
                ),
                comicinfo_progress_callback=lambda stage, current, total, unit: emit_stage_progress(
                    stage=stage,
                    current=current,
                    total=total,
                    unit=unit,
                ),
                cancellation_check=check_import_control,
            )
            cancel_requested_after_file_work = issue_id in _issue_import_cancel_requests
            _issue_import_cancel_requests.discard(issue_id)
            await session.commit()
            from pullbox.services.direct_metadata_recovery import reconcile_metadata_replacements

            await reconcile_metadata_replacements(session, issue_id)
            completed = _set_issue_import_state(
                issue_id,
                state="completed",
                message=(
                    "Import completed before cancellation could safely stop."
                    if cancel_requested_after_file_work
                    else "Import complete."
                ),
                current_file_name=result.library_file.file_name,
                current_file_stage="finalizing",
                current_file_progress_current=1,
                current_file_progress_total=1,
                current_file_progress_pct=100,
                current_file_progress_unit="steps",
                file_index=1,
                total_files=1,
                library_file_id=result.library_file.id,
                file_name=result.library_file.file_name,
                file_path=result.library_file.file_path,
                file_size=result.library_file.file_size,
                file_format=(
                    result.library_file.file_format.value
                    if hasattr(result.library_file.file_format, "value")
                    else str(result.library_file.file_format)
                ),
                match_confidence=(
                    result.library_file.match_confidence.value
                    if hasattr(result.library_file.match_confidence, "value")
                    else str(result.library_file.match_confidence)
                ),
                error_message=None,
            )
            await _queue_issue_import_progress(completed)
        except asyncio.CancelledError:
            _issue_import_cancel_requests.discard(issue_id)
            await session.rollback()
            logger.info("issue_import_run_cancelled", issue_id=issue_id)
            cancelled = _set_issue_import_state(
                issue_id,
                state="cancelled",
                message="Import cancelled.",
                error_message=None,
                current_file_stage=None,
                current_file_progress_current=None,
                current_file_progress_total=None,
                current_file_progress_pct=None,
                current_file_progress_unit=None,
            )
            await _queue_issue_import_progress(cancelled)
            raise
        except (ManualIssueImportError, ImportTargetReviewError, FileNotFoundError) as exc:
            _issue_import_cancel_requests.discard(issue_id)
            await session.rollback()
            conflict = exc if isinstance(exc, ManualIssueIdentityConflictError) else None
            copy_instead = isinstance(exc, ManualMoveRequiresCopyError)
            failed = _set_issue_import_state(
                issue_id,
                state="failed",
                message="Move stopped."
                if copy_instead
                else ("File does not match." if conflict is not None else "Import failed."),
                error_message=str(getattr(exc, "detail", exc)),
                can_choose_another_file=conflict is not None,
                copy_instead_for=request.file_path if copy_instead else None,
                linked_issue_id=conflict.linked_issue_id if conflict is not None else None,
                current_file_stage=None,
                current_file_progress_current=None,
                current_file_progress_total=None,
                current_file_progress_pct=None,
                current_file_progress_unit=None,
            )
            await _queue_issue_import_progress(failed)
        except Exception as exc:
            _issue_import_cancel_requests.discard(issue_id)
            logger.exception("issue_import_run_failed", issue_id=issue_id)
            await session.rollback()
            resource_block = classify_resource_safety_exception(exc)
            if resource_block is not None:
                blocked = _set_issue_import_state(
                    issue_id,
                    state="safety_blocked",
                    message="Safety approval required.",
                    error_message=resource_block.reason,
                    safety_exception=resource_block.to_diagnostics(),
                    current_file_stage=None,
                    current_file_progress_current=None,
                    current_file_progress_total=None,
                    current_file_progress_pct=None,
                    current_file_progress_unit=None,
                )
                await _queue_issue_import_progress(blocked)
                return
            failed = _set_issue_import_state(
                issue_id,
                state="failed",
                message="Import failed.",
                error_message=str(exc),
                current_file_stage=None,
                current_file_progress_current=None,
                current_file_progress_total=None,
                current_file_progress_pct=None,
                current_file_progress_unit=None,
            )
            await _queue_issue_import_progress(failed)
