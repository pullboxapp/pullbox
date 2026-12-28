"""Mass rename executor — rename folders and files using naming templates.

Renames comic folders and files to standardized names derived from
the project's naming templates. Supports conflict detection, case-only
renames (via temp-rename strategy), forbidden character sanitization,
and rollback.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import select

from pullbox.models.library import LibraryFile, LibraryFileStorageMode
from pullbox.services.library_rename_service import (
    _rename_path,
    _sync_file_record,
    _sync_folder_records,
)
from pullbox.services.rename_folder import folder_evidence, require_current_folder
from pullbox.services.rename_targets import rename_identity as _rename_identity
from pullbox.utilities.base_executor import (
    ApplyResult,
    ExecutionMode,
    ItemResult,
    JobExecutor,
    JobRunSummary,
    ProcessedItem,
    RuntimeLogEntry,
)

logger = structlog.get_logger(__name__)

# Characters illegal in file/folder names across Windows, macOS, Linux.
_ILLEGAL_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

_MAX_NAME_LENGTH = 255


def _sanitize_name(name: str) -> str:
    """Remove forbidden filesystem characters and trim whitespace."""
    sanitized = _ILLEGAL_CHARS.sub("", name)
    sanitized = re.sub(r"\s{2,}", " ", sanitized).strip()
    sanitized = sanitized.rstrip(". ")
    return sanitized


def _path_would_mutate_reference(
    path: Path,
    job_context: dict[str, Any] | None,
) -> bool:
    referenced_paths = (job_context or {}).get("referenced_paths", [])
    if not isinstance(referenced_paths, list):
        return False
    resolved_path = path.expanduser().resolve(strict=False)
    for referenced_value in referenced_paths:
        referenced = Path(str(referenced_value)).expanduser().resolve(strict=False)
        if referenced == resolved_path or referenced.is_relative_to(resolved_path):
            return True
    return False


def _prepare_move(
    source: Path,
    target: Path,
    identity: dict[str, int],
    *,
    staged: bool,
    undo: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check the saved receipt and supply a fresh precondition for publication."""
    folder = source.is_dir()
    previous = undo.get("identity") if undo is not None else None
    result: dict[str, Any] = {"path": str(target), "name": target.name, "identity": identity}
    if undo is not None:
        if folder:
            owner = {k: identity[k] for k in ("device", "inode")}
            # A timestamp exception requires a full receipt from the original job.
            # Keep the original checks for older timestamp and inode-only receipts.
            if "folder_digest" in undo:
                matches = isinstance(previous, dict) and all(
                    previous.get(k) == v for k, v in owner.items()
                )
            else:
                matches = previous in (identity, owner)
        else:
            matches = "folder_digest" not in undo and (previous is None or previous == identity)
        if not matches:
            raise ValueError("The renamed item changed. Review it before restoring its name.")

    if folder:
        digest, stamp = folder_evidence(source)
        if undo is not None and "folder_digest" in undo and undo["folder_digest"] != digest:
            raise ValueError(
                "The renamed folder's contents changed. Review them before restoring its name."
            )
        result["folder_digest"] = digest
        if staged:
            result["_folder_stamp"] = stamp
        else:
            require_current_folder(source, stamp)
    if not staged:
        _rename_path(source, target)
    return result


class MassRenameExecutor(JobExecutor):
    """Executor for batch folder/file renames using naming templates."""

    execution_mode = ExecutionMode.THREAD

    async def build_job_context(
        self,
        session: Any,
        job_config: dict[str, Any],
    ) -> dict[str, Any]:
        from pullbox.utilities.rename_plan import fresh_targets

        paths = [
            str(row["file_path"])
            for row in job_config.get("items", [])
            if isinstance(row, dict) and row.get("file_path") and row.get("preview_key")
        ]
        approved = await fresh_targets(session, job_config["target"], paths) if paths else {}
        referenced_paths = list(
            (
                await session.execute(
                    select(LibraryFile.file_path).where(
                        LibraryFile.storage_mode == LibraryFileStorageMode.REFERENCED
                    )
                )
            )
            .scalars()
            .all()
        )
        return {"referenced_paths": referenced_paths, "approved": approved, "stage_rename": True}

    def validate_config(self, job_config: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        target = job_config.get("target")
        if not target:
            errors.append("target is required ('folders' or 'files')")
        elif target not in ("folders", "files"):
            errors.append(f"Invalid target: {target}. Must be 'folders' or 'files'")
        if not job_config.get("template"):
            errors.append("template is required")
        return errors

    async def generate_items(
        self,
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Discover items to rename based on scope."""
        explicit_items = job_config.get("items", [])
        if isinstance(explicit_items, list) and explicit_items:
            items: list[dict[str, Any]] = []
            for item in explicit_items:
                if not isinstance(item, dict):
                    continue
                file_path = str(item.get("file_path", "")).strip()
                if not file_path:
                    continue
                items.append(
                    {
                        "file_path": file_path,
                        "operation": str(item.get("operation", "rename") or "rename"),
                        "proposed_name": str(item.get("proposed_name", "") or ""),
                        **({"preview_key": item["preview_key"]} if item.get("preview_key") else {}),
                    }
                )
            return items

        scope = job_config.get("scope", "manual")
        discovered: list[dict[str, Any]] = []

        if scope == "manual":
            for path_str in job_config.get("file_paths", []):
                path = Path(path_str)
                if path.exists():
                    discovered.append(
                        {
                            "file_path": str(path),
                            "operation": "rename",
                        }
                    )

        return discovered

    def process_item(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        """Rename a single file or folder."""
        start = time.monotonic()
        item_id = item_data.get("id", "unknown")
        file_path = item_data.get("file_path", "")
        proposed_name = item_data.get("proposed_name", "")
        source = Path(file_path)

        try:
            if _path_would_mutate_reference(source, job_context):
                return ProcessedItem(
                    item_id=item_id,
                    result=ItemResult.SKIPPED,
                    before_state={"path": str(source)},
                    after_state={"path": str(source), "reason": "referenced_file"},
                    duration_ms=int((time.monotonic() - start) * 1000),
                    warning_message="Referenced library files cannot be renamed.",
                    log_entries=[
                        (
                            "WARNING",
                            f"Skipped referenced library path: {source}",
                            {"reason": "referenced_file"},
                        )
                    ],
                )
            # Validate source exists
            if not source.exists():
                raise FileNotFoundError(f"Source not found: {source}")

            # Validate proposed name
            if not proposed_name or not proposed_name.strip():
                return ProcessedItem(
                    item_id=item_id,
                    result=ItemResult.SKIPPED,
                    before_state={"path": str(source)},
                    after_state={"path": str(source)},
                    duration_ms=int((time.monotonic() - start) * 1000),
                    warning_message="Empty proposed name",
                    log_entries=[("WARNING", "Skipped: empty proposed name", {})],
                )

            # Sanitize the proposed name
            sanitized = _sanitize_name(proposed_name)

            # Check name length
            if len(sanitized) > _MAX_NAME_LENGTH:
                raise ValueError(
                    f"Name exceeds filesystem limit ({len(sanitized)} > {_MAX_NAME_LENGTH} chars)"
                )

            target = source.parent / sanitized
            identity = _rename_identity(source)
            if item_data.get("preview_key"):
                row = (job_context or {}).get("approved", {}).get(file_path)
                if (
                    not row
                    or row.preview_key != item_data["preview_key"]
                    or row.proposed_name != proposed_name
                    or row._source_identity != identity
                ):
                    raise ValueError(
                        "The path, destination or naming policy changed. Preview the rename again."
                    )
                target = Path(row.target_path)
                sanitized = target.name

            if source == target:
                return ProcessedItem(
                    item_id=item_id,
                    result=ItemResult.SKIPPED,
                    before_state={"path": str(source)},
                    after_state={"path": str(source)},
                    duration_ms=int((time.monotonic() - start) * 1000),
                    log_entries=[("INFO", f"No change needed: {source.name}", {})],
                )

            after = _prepare_move(
                source, target, identity, staged=bool((job_context or {}).get("stage_rename"))
            )

            duration_ms = int((time.monotonic() - start) * 1000)
            return ProcessedItem(
                item_id=item_id,
                result=ItemResult.COMPLETED,
                before_state={"path": str(source), "name": source.name},
                after_state=after,
                duration_ms=duration_ms,
                log_entries=[
                    ("INFO", f"Renamed: {source.name} \u2192 {sanitized}", {}),
                ],
            )

        except Exception as exc:
            duration_ms = int((time.monotonic() - start) * 1000)
            return ProcessedItem(
                item_id=item_id,
                result=ItemResult.FAILED,
                before_state={"path": file_path},
                duration_ms=duration_ms,
                error_message=str(exc),
                log_entries=[
                    ("ERROR", f"Rename failed for {file_path}: {exc}", {}),
                ],
            )

    def rollback_item(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        """Restore original name."""
        start = time.monotonic()
        item_id = item_data.get("id", "unknown")

        try:
            before_state = item_data.get("before_state", {})
            after_state = item_data.get("after_state", {})
            if isinstance(before_state, str):
                before_state = json.loads(before_state)
            if isinstance(after_state, str):
                after_state = json.loads(after_state)

            renamed_path = Path(after_state.get("path", ""))
            original_path = Path(before_state.get("path", ""))

            if not renamed_path.exists():
                raise FileNotFoundError(f"Renamed file/folder not found: {renamed_path}")

            if _path_would_mutate_reference(renamed_path, job_context):
                raise ValueError("Referenced library files cannot be renamed.")
            identity = _rename_identity(renamed_path)
            after = _prepare_move(
                renamed_path,
                original_path,
                identity,
                staged=bool((job_context or {}).get("stage_rename")),
                undo=after_state,
            )

            duration_ms = int((time.monotonic() - start) * 1000)
            return ProcessedItem(
                item_id=item_id,
                result=ItemResult.COMPLETED,
                before_state={"path": str(renamed_path), "name": renamed_path.name},
                after_state=after,
                duration_ms=duration_ms,
                log_entries=[
                    ("INFO", f"Rolled back: {renamed_path.name} \u2192 {original_path.name}", {}),
                ],
            )
        except Exception as exc:
            duration_ms = int((time.monotonic() - start) * 1000)
            return ProcessedItem(
                item_id=item_id,
                result=ItemResult.FAILED,
                duration_ms=duration_ms,
                error_message=f"Rollback failed: {exc}",
                log_entries=[("ERROR", f"Rollback failed: {exc}", {})],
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
        if processed.result != ItemResult.COMPLETED or not processed.after_state:
            return ApplyResult()

        target = str(job_config.get("target", "") or "")
        before_path = str(item_data.get("file_path", "") or "")
        after_path = str(processed.after_state.get("path", "") or "")
        if not before_path or not after_path or before_path == after_path:
            return ApplyResult()

        if target == "files":
            await _sync_file_record(session, before_path=before_path, after_path=after_path)
            return ApplyResult(
                extra_logs=[
                    RuntimeLogEntry(
                        level="INFO",
                        message=(
                            "Updated library file path: "
                            f"{Path(before_path).name} -> {Path(after_path).name}"
                        ),
                        file_path=after_path,
                        extra={
                            "previous_path": before_path,
                            "updated_path": after_path,
                            "record_type": "library_file",
                        },
                    )
                ]
            )

        if target == "folders":
            await _sync_folder_records(session, before_path=before_path, after_path=after_path)
            return ApplyResult(
                extra_logs=[
                    RuntimeLogEntry(
                        level="INFO",
                        message=(
                            "Updated series path: "
                            f"{Path(before_path).name} -> {Path(after_path).name}"
                        ),
                        file_path=after_path,
                        extra={
                            "previous_path": before_path,
                            "updated_path": after_path,
                            "record_type": "series",
                        },
                    )
                ]
            )

        return ApplyResult()

    @staticmethod
    async def apply_rollback_result(
        session: Any,
        item_data: dict[str, Any],
        processed: ProcessedItem,
    ) -> ApplyResult:
        if (
            processed.result != ItemResult.COMPLETED
            or not processed.before_state
            or not processed.after_state
        ):
            return ApplyResult()

        before_path = str(processed.before_state.get("path", "") or "")
        after_path = str(processed.after_state.get("path", "") or "")
        target = str(item_data.get("original_target", "") or "")
        if not before_path or not after_path or before_path == after_path:
            return ApplyResult()

        if target == "files":
            await _sync_file_record(session, before_path=before_path, after_path=after_path)
            return ApplyResult(
                extra_logs=[
                    RuntimeLogEntry(
                        level="INFO",
                        message=(
                            "Updated library file path: "
                            f"{Path(before_path).name} -> {Path(after_path).name}"
                        ),
                        file_path=after_path,
                        extra={
                            "previous_path": before_path,
                            "updated_path": after_path,
                            "record_type": "library_file",
                        },
                    )
                ]
            )

        if target == "folders":
            await _sync_folder_records(session, before_path=before_path, after_path=after_path)
            return ApplyResult(
                extra_logs=[
                    RuntimeLogEntry(
                        level="INFO",
                        message=(
                            "Updated series path: "
                            f"{Path(before_path).name} -> {Path(after_path).name}"
                        ),
                        file_path=after_path,
                        extra={
                            "previous_path": before_path,
                            "updated_path": after_path,
                            "record_type": "series",
                        },
                    )
                ]
            )

        return ApplyResult()
