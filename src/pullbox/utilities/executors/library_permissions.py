"""Library permission utility executor."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import time
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker

from pullbox.core.library_permission_engine import (
    PermissionAction,
    PermissionChangeResult,
    PermissionReason,
    PermissionTargetKind,
    apply_permission_change,
)
from pullbox.core.library_permissions import (
    PermissionPolicyError,
    format_mode,
    parse_permission_mode,
)
from pullbox.utilities.base_executor import (
    ApplyResult,
    ExecutionMode,
    FinalizeResult,
    ItemResult,
    JobExecutor,
    JobRunSummary,
    ProcessedItem,
    RuntimeLogEntry,
)
from pullbox.utilities.permission_plan import (
    PermissionScope,
    fingerprint,
    load_permission_scope,
    plan_items,
    target_owner,
)

_SCOPES = frozenset({"library", "root", "folder", "paths"})
_RUN_MODES = frozenset({"dry_run", "apply"})


class LibraryPermissionsExecutor(JobExecutor):
    """Executor for dry-run, apply, and rollback chmod maintenance jobs."""

    execution_mode = ExecutionMode.THREAD

    def validate_config(self, job_config: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        scope = str(job_config.get("scope", "") or "").strip()
        run_mode = str(job_config.get("run_mode", "") or "").strip()

        if not scope:
            errors.append("scope is required")
        elif scope not in _SCOPES:
            errors.append(f"Invalid scope: {scope}. Must be one of: {', '.join(sorted(_SCOPES))}")

        if not run_mode:
            errors.append("run_mode is required")
        elif run_mode not in _RUN_MODES:
            errors.append(
                f"Invalid run_mode: {run_mode}. Must be one of: {', '.join(sorted(_RUN_MODES))}"
            )

        if "items" in job_config:
            errors.append("Use the permission preview instead of supplying items")
        if run_mode == "apply" and not isinstance(job_config.get("preview_token"), str):
            errors.append("Review the permission preview before applying changes")
        for key in ("include_artwork", "include_arc_copies", "include_files", "include_folders"):
            if key in job_config and not isinstance(job_config[key], bool):
                errors.append(f"{key} must be true or false")
        if run_mode == "apply" and job_config.get("confirm_apply") is not True:
            errors.append("confirm_apply must be true for permission apply jobs")

        include_files = _bool_config(job_config.get("include_files", True))
        include_folders = _bool_config(job_config.get("include_folders", True))
        if not include_files and not include_folders:
            errors.append("At least one of include_files or include_folders must be true")

        if include_folders:
            _append_mode_error(errors, job_config.get("folder_mode", "755"), "folder")
        if include_files:
            _append_mode_error(errors, job_config.get("file_mode", "644"), "file")

        if scope == "folder" and not str(job_config.get("selected_path", "") or "").strip():
            errors.append("selected_path is required for folder scope")
        if scope == "root" and job_config.get("library_root_id") in (None, ""):
            errors.append("library_root_id is required for root scope")
        if scope == "paths" and (
            not isinstance(job_config.get("file_paths"), list)
            or not job_config["file_paths"]
            or not all(isinstance(i, str) and i for i in job_config["file_paths"])
        ):
            errors.append("file_paths is required for paths scope")

        return errors

    async def build_job_context(
        self,
        session: Any,
        job_config: dict[str, Any],
    ) -> dict[str, Any]:
        scope = await load_permission_scope(session)
        await asyncio.to_thread(scope.selections, job_config)
        return {"scope": scope, "sessions": async_sessionmaker(session.bind)}

    async def generate_items(
        self,
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        # Apply jobs are frozen at admission, never discovered by a worker.
        if job_config.get("run_mode") == "apply":
            raise ValueError("Missing approved permission items. Preview again.")
        if not job_context or not isinstance(job_context.get("scope"), PermissionScope):
            raise ValueError("Missing permission scope.")
        items = await asyncio.to_thread(plan_items, job_config, job_context["scope"])
        return [
            dict(i, operation="permission_dry_run")
            for i in items
            if i["previous_mode"] != i["requested_mode"]
        ]

    def get_execution_mode(
        self, job_config: dict[str, Any], job_context: dict[str, Any] | None = None
    ) -> ExecutionMode:
        return (
            ExecutionMode.ASYNC if job_config.get("run_mode") == "apply" else ExecutionMode.THREAD
        )

    async def process_item_async(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        if not job_context:
            raise ValueError("Missing permission scope.")
        path = Path(item_data["file_path"])
        async with job_context["sessions"]() as session:
            scope = await load_permission_scope(
                session, target=path, is_file=item_data.get("target_kind") == "file"
            )
        return await asyncio.to_thread(self.process_item, item_data, job_config, {"scope": scope})

    def process_item(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        start = time.monotonic()
        item_id = str(item_data.get("id", "unknown"))
        path = Path(str(item_data.get("file_path", "")))
        run_mode = str(job_config.get("run_mode", "dry_run") or "dry_run")

        try:
            scope = (job_context or {}).get("scope")
            if run_mode == "apply":
                if (
                    not isinstance(scope, PermissionScope)
                    or not item_data.get("owner")
                    or not job_config.get("preview_token")
                    or job_config.get("confirm_apply") is not True
                    or item_data.get("operation") != "permission_apply"
                    or target_owner(scope, path, job_config) != item_data["owner"]
                ):
                    raise _TargetChangedError
                result = _apply_reviewed(path, item_data, job_config)
            else:
                requested_mode = _requested_mode_for_path(path, job_config)
                result = apply_permission_change(path, requested_mode, dry_run=True)
            payload = result.serialized()
            duration_ms = int((time.monotonic() - start) * 1000)
            item_result = _item_result_for_action(result.action)
            log_level = _log_level_for_action(result.action)

            return ProcessedItem(
                item_id=item_id,
                result=item_result,
                before_state={
                    "path": str(path),
                    "previous_mode": payload["previous_mode"],
                    "target_kind": payload["target_kind"],
                },
                after_state=payload,
                duration_ms=duration_ms,
                error_message=result.error_message if item_result == ItemResult.FAILED else None,
                warning_message=_warning_for_payload(payload, item_result),
                log_entries=[
                    (
                        log_level,
                        _message_for_payload(payload),
                        payload,
                    )
                ],
            )
        except (_TargetChangedError, FileNotFoundError, NotADirectoryError):
            message = "File, permissions or library ownership changed. Preview again."
            return ProcessedItem(
                item_id=item_id,
                result=ItemResult.SKIPPED,
                before_state=item_data,
                after_state={"path": str(path), "reason": "preview_changed"},
                warning_message=message,
                duration_ms=int((time.monotonic() - start) * 1000),
                log_entries=[("WARNING", message, {"path": str(path)})],
            )
        except Exception as exc:
            duration_ms = int((time.monotonic() - start) * 1000)
            return ProcessedItem(
                item_id=item_id,
                result=ItemResult.FAILED,
                before_state={"path": str(path)},
                duration_ms=duration_ms,
                error_message=str(exc),
                log_entries=[("ERROR", f"Permission change failed for {path}: {exc}", {})],
            )

    def rollback_item(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        start = time.monotonic()
        item_id = str(item_data.get("id", "unknown"))
        path = Path(str(item_data.get("file_path", "")))

        try:
            before_state = _state_dict(item_data.get("before_state"))
            after_state = _state_dict(item_data.get("after_state"))
            previous_mode = _parse_stored_mode(before_state.get("previous_mode"))
            applied_mode = _parse_stored_mode(after_state.get("resulting_mode"))

            if previous_mode is None or applied_mode is None:
                return _rollback_skipped(
                    item_id,
                    start,
                    "Permission item does not have rollback mode data",
                    path,
                )
            if not path.exists() and not path.is_symlink():
                return _rollback_skipped(item_id, start, "Path no longer exists", path)

            current_mode = stat.S_IMODE(path.lstat().st_mode)
            if current_mode != applied_mode:
                return _rollback_skipped(
                    item_id,
                    start,
                    "Path mode changed after apply; rollback skipped",
                    path,
                    current_mode=current_mode,
                    applied_mode=applied_mode,
                )

            result = apply_permission_change(
                path,
                previous_mode,
                dry_run=False,
                skip_hardlinks=True,
                skip_symlinks=True,
            )
            payload = result.serialized()
            duration_ms = int((time.monotonic() - start) * 1000)
            item_result = _item_result_for_action(result.action)
            return ProcessedItem(
                item_id=item_id,
                result=item_result,
                before_state=after_state,
                after_state=payload,
                duration_ms=duration_ms,
                error_message=result.error_message if item_result == ItemResult.FAILED else None,
                warning_message=_warning_for_payload(payload, item_result),
                log_entries=[
                    (_log_level_for_action(result.action), _message_for_payload(payload), payload)
                ],
            )
        except Exception as exc:
            duration_ms = int((time.monotonic() - start) * 1000)
            return ProcessedItem(
                item_id=item_id,
                result=ItemResult.FAILED,
                duration_ms=duration_ms,
                error_message=f"Permission rollback failed: {exc}",
                log_entries=[("ERROR", f"Permission rollback failed for {path}: {exc}", {})],
            )

    async def apply_item_result(
        self,
        session: Any,
        item: Any,
        item_data: dict[str, Any],
        processed: ProcessedItem,
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None,
        summary: JobRunSummary,
    ) -> ApplyResult:
        action = str(processed.after_state.get("action", "") or "")
        if action:
            counts = summary.metadata.setdefault("permission_actions", {})
            if isinstance(counts, dict):
                counts[action] = int(counts.get(action, 0)) + 1
        return ApplyResult()

    async def finalize_job(
        self,
        session: Any,
        job: Any,
        summary: JobRunSummary,
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None,
    ) -> FinalizeResult:
        final_parts = ["apply mode" if job_config.get("run_mode") == "apply" else "dry-run mode"]
        capabilities = (job_context or {}).get("permission_capabilities", [])
        unsupported_count = 0
        if isinstance(capabilities, list):
            unsupported_count = sum(
                1
                for capability in capabilities
                if isinstance(capability, dict) and capability.get("supported") is False
            )
        if unsupported_count:
            label = "root" if unsupported_count == 1 else "roots"
            final_parts.append(f"{unsupported_count} {label} unsupported")

        return FinalizeResult(
            extra_logs=[
                RuntimeLogEntry(
                    level="INFO",
                    message=(
                        "Library permissions utility is chmod-only; ownership and group "
                        "changes are not attempted."
                    ),
                    extra={
                        "ownership_capability": "unsupported",
                        "chown_attempted": False,
                        "chgrp_attempted": False,
                    },
                )
            ],
            final_parts=final_parts,
            final_log_level="WARNING" if unsupported_count else None,
        )


def _append_mode_error(errors: list[str], value: object, target_kind: str) -> None:
    try:
        parse_permission_mode(str(value), target_kind=target_kind)  # type: ignore[arg-type]
    except PermissionPolicyError as exc:
        errors.append(str(exc))


def _bool_config(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


class _TargetChangedError(Exception):
    """The reviewed target can no longer be safely modified."""


def _apply_reviewed(
    path: Path, item: dict[str, Any], config: dict[str, Any]
) -> PermissionChangeResult:
    folder = item.get("target_kind") == "folder"
    kind = PermissionTargetKind.FOLDER if folder else PermissionTargetKind.FILE
    mode = parse_permission_mode(
        str(config.get("folder_mode", "755") if folder else config.get("file_mode", "644")),
        target_kind="folder" if folder else "file",
    )
    if (
        not path.is_absolute()
        or ".." in path.parts
        or not path.name
        or not config.get("include_folders" if folder else "include_files", True)
        or format_mode(mode) != item.get("requested_mode")
        or path.resolve() != path
    ):
        raise _TargetChangedError
    # Pin every directory and the final object. A path swap must never redirect chmod.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path.anchor, flags | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        with_fd = os.open(path.name, flags | (os.O_DIRECTORY if folder else 0), dir_fd=fd)
        try:
            st = os.fstat(with_fd)
            if (
                fingerprint(st) != item.get("identity")
                or format_mode(st.st_mode) != item["previous_mode"]
                or (folder and not stat.S_ISDIR(st.st_mode))
                or (not folder and (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1))
            ):
                raise _TargetChangedError
            previous = stat.S_IMODE(st.st_mode)
            os.fchmod(with_fd, mode)
            resulting = stat.S_IMODE(os.fstat(with_fd).st_mode)
        finally:
            os.close(with_fd)
    finally:
        os.close(fd)
    applied = resulting == mode
    return PermissionChangeResult(
        path,
        kind,
        PermissionAction.APPLIED if applied else PermissionAction.UNSUPPORTED,
        PermissionReason.APPLIED if applied else PermissionReason.CHMOD_IGNORED,
        mode,
        previous,
        resulting,
    )


def _requested_mode_for_path(path: Path, job_config: dict[str, Any]) -> int:
    try:
        path_stat = path.lstat()
    except FileNotFoundError:
        return parse_permission_mode(str(job_config.get("file_mode", "644")), target_kind="file")

    if stat.S_ISDIR(path_stat.st_mode) and not path.is_symlink():
        return parse_permission_mode(
            str(job_config.get("folder_mode", "755")), target_kind="folder"
        )
    return parse_permission_mode(str(job_config.get("file_mode", "644")), target_kind="file")


def _item_result_for_action(action: PermissionAction) -> ItemResult:
    if action == PermissionAction.FAILED:
        return ItemResult.FAILED
    if action in {PermissionAction.SKIPPED, PermissionAction.UNSUPPORTED}:
        return ItemResult.SKIPPED
    return ItemResult.COMPLETED


def _log_level_for_action(action: PermissionAction) -> str:
    if action == PermissionAction.FAILED:
        return "ERROR"
    if action in {PermissionAction.SKIPPED, PermissionAction.UNSUPPORTED}:
        return "WARNING"
    return "INFO"


def _warning_for_payload(payload: dict[str, object], item_result: ItemResult) -> str | None:
    if item_result != ItemResult.SKIPPED:
        return None
    return str(payload.get("reason") or "permission_skipped")


def _message_for_payload(payload: dict[str, object]) -> str:
    return f"Permission {payload.get('action')} for {payload.get('path')} ({payload.get('reason')})"


def _state_dict(raw: object) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _parse_stored_mode(value: object) -> int | None:
    if value is None:
        return None
    raw = str(value).strip()
    if raw.startswith("0") and len(raw) == 4:
        raw = raw[1:]
    if len(raw) != 3 or any(char not in "01234567" for char in raw):
        return None
    return int(raw, 8)


def _rollback_skipped(
    item_id: str,
    start: float,
    message: str,
    path: Path,
    *,
    current_mode: int | None = None,
    applied_mode: int | None = None,
) -> ProcessedItem:
    payload: dict[str, object] = {
        "path": str(path),
        "reason": "rollback_skipped",
    }
    if current_mode is not None:
        payload["current_mode"] = format_mode(current_mode)
    if applied_mode is not None:
        payload["applied_mode"] = format_mode(applied_mode)
    return ProcessedItem(
        item_id=item_id,
        result=ItemResult.SKIPPED,
        duration_ms=int((time.monotonic() - start) * 1000),
        warning_message=message,
        log_entries=[("WARNING", message, payload)],
    )
