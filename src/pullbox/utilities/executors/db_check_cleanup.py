"""Database check & cleanup executor — detect and fix data integrity issues.

Two-phase operation: preview (read-only detection) then execute
(user-selected actions). Detects orphaned records (DB pointing to
missing files), stale files (on disk but not in DB), path/root drift,
and metadata refresh work for tracked library files.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import structlog

from pullbox.core.filesystem_scan import iter_supported_files
from pullbox.utilities.base_executor import (
    ApplyResult,
    ExecutionMode,
    ItemResult,
    JobExecutor,
    JobRunSummary,
    ProcessedItem,
    RuntimeLogEntry,
)
from pullbox.utilities.db_check_plan import apply_checked, execution_plan, key

logger = structlog.get_logger(__name__)

_COMIC_EXTENSIONS = frozenset({".cbz", ".cbr", ".cb7", ".cbt", ".pdf", ".epub"})

_VALID_CHECKS = frozenset({"orphans", "stale", "referential", "reindex", "optimize"})
_IGNORED_STALE_DIR_NAMES = frozenset({".trash"})


# ── Detection Functions (standalone, testable) ─────────────────


def detect_orphaned_records(
    records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Find DB records whose file_path points to a nonexistent file.

    Records with NULL or empty file_path are excluded (valid for
    wanted/missing issues that don't have files yet).

    Args:
        records: List of dicts with 'id' and 'file_path' keys.

    Returns:
        List of record dicts where the file is missing from disk.
    """
    orphans: list[dict[str, Any]] = []
    for record in records:
        file_path = record.get("file_path")
        if not file_path:
            continue
        if not Path(file_path).exists():
            orphans.append(record)
    return orphans


def detect_stale_files(
    library_root: Path,
    known_paths: set[str],
) -> list[dict[str, Any]]:
    """Find comic files on disk that are not tracked in the database.

    Only files with comic extensions (.cbz, .cbr, etc.) are checked.
    Non-comic files (readme.txt, cover.jpg, etc.) are ignored.

    Args:
        library_root: Root directory to scan.
        known_paths: Set of file paths tracked in the database.

    Returns:
        List of dicts with 'path' and 'size' for each stale file.
    """
    if not library_root.exists():
        return []

    stale: list[dict[str, Any]] = []
    for path in iter_supported_files(library_root, _COMIC_EXTENSIONS):
        try:
            relative_parts = path.relative_to(library_root).parts[:-1]
        except ValueError:
            relative_parts = ()
        if any(part.lower() in _IGNORED_STALE_DIR_NAMES for part in relative_parts):
            continue
        if str(path) not in known_paths:
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            stale.append({"path": str(path), "size": size})
    return stale


# ── Executor ───────────────────────────────────────────────────


class DBCheckCleanupExecutor(JobExecutor):
    """Two-phase executor: preview detects issues, execute applies fixes.

    Config keys:
        checks: List of check types to run (orphans, stale, referential, reindex)
        mode: "preview" (read-only) or "execute" (apply actions)
        library_root: Path to library root (for stale file detection)
    """

    execution_mode = ExecutionMode.SERIAL

    def validate_config(self, job_config: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        checks = job_config.get("checks")
        if not checks:
            errors.append("checks is required (list of check types)")
        elif isinstance(checks, list):
            for check in checks:
                if check not in _VALID_CHECKS:
                    errors.append(
                        f"Unknown check type: {check}. Valid: {', '.join(sorted(_VALID_CHECKS))}"
                    )
        return errors

    async def build_job_context(self, session: Any, job_config: dict[str, Any]) -> dict[str, Any]:
        return await execution_plan(session, job_config)

    async def generate_items(
        self, job_config: dict[str, Any], job_context: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        items = []
        current = job_context or {}
        for action in job_config.get("actions", []):
            if (
                action.get("operation") == "reindex"
                and action.get("record_type") == "library"
                and current.get("approved", {}).get(key(action)) == action.get("context")
                and current.get("reindex")
            ):
                items.extend(current["reindex"])
            else:
                items.append(action)
        return items

    def process_item(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        """Execute or preview a single cleanup action."""
        start = time.monotonic()
        item_id = item_data.get("id", "unknown")
        operation = item_data.get("operation", "check")
        mode = job_config.get("mode", "preview")

        try:
            # Skip actions in preview mode
            if mode == "preview":
                return ProcessedItem(
                    item_id=item_id,
                    result=ItemResult.SKIPPED,
                    before_state=item_data,
                    duration_ms=int((time.monotonic() - start) * 1000),
                    log_entries=[
                        ("INFO", f"Preview: {operation} — {item_data.get('description', '')}", {}),
                    ],
                )

            # Skip explicitly skipped items
            if operation == "skip":
                return ProcessedItem(
                    item_id=item_id,
                    result=ItemResult.SKIPPED,
                    duration_ms=int((time.monotonic() - start) * 1000),
                    log_entries=[("INFO", "Skipped by user", {})],
                )

            return ProcessedItem(
                item_id=item_id,
                result=ItemResult.COMPLETED,
                before_state=item_data,
                duration_ms=int((time.monotonic() - start) * 1000),
            )
        except (KeyError, ValueError) as exc:
            return ProcessedItem(item_id=item_id, result=ItemResult.FAILED, error_message=str(exc))

    def rollback_item(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        """Record rollback intent for DB cleanup actions.

        Full DB rollback would re-insert deleted records from before_state.
        For now, records the rollback action.
        """
        start = time.monotonic()
        item_id = item_data.get("id", "unknown")
        duration_ms = int((time.monotonic() - start) * 1000)

        return ProcessedItem(
            item_id=item_id,
            result=ItemResult.COMPLETED,
            duration_ms=duration_ms,
            log_entries=[
                ("INFO", f"Rollback recorded for {item_id}", {}),
            ],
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
        if processed.result != ItemResult.COMPLETED:
            return ApplyResult()

        operation = item_data.get("operation", "skip")
        if operation == "skip":
            return ApplyResult()
        reason = await apply_checked(session, item_data, job_context or {})
        if reason:
            item.warning_message = reason
            return ApplyResult(
                warning_increment=1,
                warning_message=reason,
                extra_logs=[
                    RuntimeLogEntry(
                        level="WARNING", message=reason, file_path=item_data.get("file_path")
                    )
                ],
            )
        return ApplyResult(
            extra_logs=[
                RuntimeLogEntry(
                    level="INFO",
                    message=f"Database Check: {operation} completed.",
                    file_path=item_data.get("file_path"),
                )
            ]
        )
