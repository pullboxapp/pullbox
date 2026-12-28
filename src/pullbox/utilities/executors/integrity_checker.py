"""File integrity checker executor — verify comic archive integrity.

Supports quick scan (archive opens, files countable) and deep scan
(every image decoded and verified). Exports standalone
check_file_integrity() for download post-processing reuse.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.orm import load_only, selectinload

from pullbox.core.exceptions import ValidationError
from pullbox.core.filesystem_scan import iter_supported_files
from pullbox.services.archive_metadata_publication import _fingerprint
from pullbox.services.db_check_continuity import bindings
from pullbox.services.rescan_checksums import digest_evidence
from pullbox.utilities import integrity_receipts
from pullbox.utilities.base_executor import (
    ApplyResult,
    ExecutionMode,
    ItemResult,
    JobExecutor,
    JobRunSummary,
    ProcessedItem,
    RuntimeLogEntry,
)
from pullbox.utilities.executors.integrity_checks import (
    SCAN_EXTENSIONS as _SCAN_EXTENSIONS,
)
from pullbox.utilities.executors.integrity_checks import (
    IntegrityResult,
    check_file_integrity,
)
from pullbox.utilities.executors.integrity_inspection import inspect
from pullbox.utilities.logging_config import persist_runtime_utility_log
from pullbox.utilities.settings import resolve_utility_directory

logger = structlog.get_logger(__name__)
_background_search_tasks: set[asyncio.Task[None]] = set()
__all__ = ["IntegrityCheckerExecutor", "IntegrityResult", "check_file_integrity"]

_VALID_CORRUPT_ACTIONS = frozenset({"report", "quarantine"})


def _resolve_effective_trash_directory(trash_folder: str | None) -> Path:
    from pullbox.config import get_settings

    settings = get_settings()
    return resolve_utility_directory(
        db_value=(trash_folder or "").strip(),
        default_parent=settings.library_root,
        default_subdir=".trash",
        library_root=settings.library_root,
        data_dir=settings.data_dir,
    )


def _is_relative_to(path: Path, other: Path) -> bool:
    try:
        path.relative_to(other)
        return True
    except ValueError:
        return False


def _common_parent(paths: list[Path]) -> Path | None:
    existing = [path.parent for path in paths if path.exists()]
    if not existing:
        return None
    return Path(os.path.commonpath([str(path) for path in existing]))


def _relative_trash_path(source: Path, relative_to: Path | None) -> str:
    if relative_to is None:
        return source.name
    try:
        return str(source.relative_to(relative_to))
    except ValueError:
        return source.name


class IntegrityCheckerExecutor(JobExecutor):
    """Job queue executor for batch file integrity checking."""

    _SCAN_EXTENSIONS = _SCAN_EXTENSIONS
    execution_mode = ExecutionMode.PROCESS

    async def build_job_context(
        self,
        session: Any,
        job_config: dict[str, Any],
    ) -> dict[str, Any]:
        """Preload tracked library-file metadata using the caller's session."""
        from pullbox.models import Issue
        from pullbox.models.library import LibraryFile, LibraryRoot

        result = await session.execute(
            select(LibraryFile, LibraryRoot.path, Issue)
            .outerjoin(LibraryFile.library_root)
            .outerjoin(LibraryFile.issue)
            .options(
                load_only(
                    Issue.integrity_status,
                    Issue.integrity_checked_at,
                    Issue.integrity_details,
                )
            )
            .order_by(LibraryFile.file_path)
        )

        tracked_files: dict[str, dict[str, Any]] = {}
        library_items: list[dict[str, Any]] = []
        rows = result.all()
        files = [file for file, _, _ in rows]
        copies = Counter(file.issue_id or file.copy_issue_id for file in files)
        digests, _ = await digest_evidence(session, files)
        proofs = (
            await bindings(session, [file.issue_id for file in files if file.issue_id])
            if job_config.get("corrupt_action") == "quarantine"
            else {}
        )
        for library_file, root_path, issue in rows:
            payload = {
                "library_file_id": library_file.id,
                "issue_id": library_file.issue_id,
                "expected_digest": digests[library_file.id],
                "multiple_copies": copies[library_file.issue_id] > 1,
                "owner_proof": proofs.get(library_file.issue_id or 0),
                "scan_stamp": integrity_receipts.scan_stamp(
                    library_file, issue, digests[library_file.id]
                ),
                "library_root_path": root_path,
                "storage_mode": library_file.storage_mode.value,
            }
            tracked_files[library_file.file_path] = payload
            library_items.append(
                {
                    "file_path": library_file.file_path,
                    "owner_proof": payload["owner_proof"],
                    "scan_stamp": payload["scan_stamp"],
                    "library_file_id": library_file.id,
                    "library_root_path": root_path,
                    "storage_mode": library_file.storage_mode.value,
                }
            )

        return {
            "tracked_files": tracked_files,
            "library_items": library_items,
        }

    def validate_config(self, job_config: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        depth = str(job_config.get("scan_depth", "quick") or "quick")
        if depth not in {"quick", "deep"}:
            errors.append(f"Invalid scan_depth: {depth}. Must be 'quick' or 'deep'")

        corrupt_action = str(job_config.get("corrupt_action", "report") or "report").lower()
        if corrupt_action not in _VALID_CORRUPT_ACTIONS:
            errors.append("corrupt_action must be one of: report, quarantine")

        requeue_search = job_config.get("requeue_search", False)
        if not isinstance(requeue_search, bool):
            errors.append("requeue_search must be true or false")

        if corrupt_action == "quarantine":
            try:
                _resolve_effective_trash_directory(str(job_config.get("trash_folder", "") or ""))
            except Exception as exc:
                errors.append(f"Invalid trash_folder: {exc}")
        return errors

    async def _enrich_paths_with_library_data(
        self,
        candidate_paths: list[Path],
        job_context: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        if not candidate_paths:
            return []

        tracked_files = (
            (job_context or {}).get("tracked_files", {})
            if isinstance((job_context or {}).get("tracked_files", {}), dict)
            else {}
        )

        items: list[dict[str, Any]] = []
        for path in candidate_paths:
            item: dict[str, Any] = {
                "file_path": str(path),
                "operation": "check",
            }
            tracked = tracked_files.get(str(path))
            if isinstance(tracked, dict):
                library_file_id = tracked.get("library_file_id")
                if isinstance(library_file_id, int):
                    item["library_file_id"] = library_file_id
                    item["owner_proof"] = tracked.get("owner_proof")
                    item["scan_stamp"] = tracked.get("scan_stamp")
                library_root_path = tracked.get("library_root_path")
                if isinstance(library_root_path, str) and library_root_path:
                    item["trash_relative_path"] = _relative_trash_path(
                        path,
                        Path(library_root_path),
                    )
                storage_mode = tracked.get("storage_mode")
                if isinstance(storage_mode, str):
                    item["storage_mode"] = storage_mode
            items.append(item)
        return items

    async def generate_items(
        self,
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Discover files to check based on scope."""
        scope = str(job_config.get("scope", "manual") or "manual").strip().lower()
        candidate_paths: list[Path] = []
        folder_roots: list[Path] = []
        trash_dir = _resolve_effective_trash_directory(
            str(job_config.get("trash_folder", "") or "")
        )

        if scope == "manual":
            for path_str in job_config.get("file_paths", []):
                path = Path(str(path_str))
                if path.suffix.lower() in self._SCAN_EXTENSIONS:
                    candidate_paths.append(path)

        elif scope == "folder":
            scan_folders = [
                Path(str(path).strip())
                for path in job_config.get("scan_folders", [])
                if str(path).strip()
            ]
            if not scan_folders:
                scan_folder = str(job_config.get("scan_folder", "")).strip()
                if scan_folder:
                    scan_folders = [Path(scan_folder)]

            folder_roots = scan_folders
            for folder in scan_folders:
                if not folder.is_dir():
                    continue
                for file_path in iter_supported_files(folder, self._SCAN_EXTENSIONS):
                    if _is_relative_to(file_path, trash_dir):
                        continue
                    candidate_paths.append(file_path)

        elif scope == "library":
            context_items = (job_context or {}).get("library_items", [])
            if not isinstance(context_items, list):
                context_items = []
            items: list[dict[str, Any]] = []
            for raw_item in context_items:
                if not isinstance(raw_item, dict):
                    continue
                file_path_value = raw_item.get("file_path")
                library_file_id = raw_item.get("library_file_id")
                if not isinstance(file_path_value, str) or not isinstance(library_file_id, int):
                    continue
                path = Path(file_path_value)
                if path.suffix.lower() not in self._SCAN_EXTENSIONS or _is_relative_to(
                    path, trash_dir
                ):
                    continue
                item: dict[str, Any] = {
                    "file_path": file_path_value,
                    "operation": "check",
                    "library_file_id": library_file_id,
                    "owner_proof": raw_item.get("owner_proof"),
                    "scan_stamp": raw_item.get("scan_stamp"),
                }
                storage_mode = raw_item.get("storage_mode")
                if isinstance(storage_mode, str):
                    item["storage_mode"] = storage_mode
                library_root_path = raw_item.get("library_root_path")
                if isinstance(library_root_path, str) and library_root_path:
                    item["trash_relative_path"] = _relative_trash_path(
                        path,
                        Path(library_root_path),
                    )
                items.append(item)
            return items

        deduped_paths = list(dict.fromkeys(candidate_paths))
        items = await self._enrich_paths_with_library_data(deduped_paths, job_context)

        relative_to: Path | None = None
        if scope == "folder":
            if len(folder_roots) == 1:
                relative_to = folder_roots[0]
            elif folder_roots:
                relative_to = Path(os.path.commonpath([str(path) for path in folder_roots]))
        elif scope == "manual":
            relative_to = _common_parent(deduped_paths)

        for item in items:
            if item.get("trash_relative_path"):
                continue
            item["trash_relative_path"] = _relative_trash_path(
                Path(str(item["file_path"])), relative_to
            )
        return items

    def process_item(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        """Check a single file's integrity."""
        start = time.monotonic()
        item_id = str(item_data.get("id", "unknown") or "unknown")
        file_path = str(item_data.get("file_path", "") or "")
        deep = str(job_config.get("scan_depth", "quick") or "quick") == "deep"
        corrupt_action = str(job_config.get("corrupt_action", "report") or "report").lower()
        path = Path(file_path)
        tracked = (job_context or {}).get("tracked_files", {}).get(file_path, {})
        expected = tracked.get("expected_digest")
        result, fingerprint = inspect(path, deep)
        archive_status = result.status
        checksum = "unverified"
        if result.file_hash and expected:
            checksum = "matched" if expected == result.file_hash else "mismatch"
        if checksum == "mismatch":
            if result.status == "healthy":
                result.status = "warning"
            result.warnings.append(
                "The file checksum changed. Review this copy. "
                "The saved checksum and file were left unchanged."
            )
        elif result.status == "healthy" and tracked and checksum == "unverified":
            result.warnings.append(
                "Readable, but no verified checksum. "
                "Review Legacy file checksums in Reconcile metadata."
            )

        after: dict[str, Any] = {
            "status": result.status,
            "archive_status": archive_status,
            "checksum_status": checksum,
            "page_count": result.page_count,
            "file_hash": result.file_hash,
            "fingerprint": fingerprint,
            "warnings": result.warnings,
            "errors": result.errors,
            "action": "report",
        }
        candidate = False
        if archive_status == "corrupt" and corrupt_action == "quarantine":
            if item_data.get("storage_mode") == "referenced":
                reason = "referenced_file"
                message = "Referenced files stay in place."
            elif not tracked.get("issue_id") or not item_data.get("library_file_id"):
                reason = "unregistered_file"
                message = "No primary issue registration. Review this file manually."
            elif tracked.get("multiple_copies"):
                reason = "multiple_copies"
                message = "This issue has multiple copies. Review them before removing any file."
            elif checksum != "matched":
                reason = f"checksum_{checksum}"
                message = "No matching trusted checksum. Review this file before removing it."
            else:
                reason = message = ""
                candidate = True
            if reason:
                after["quarantine_blocked_reason"] = reason
                result.warnings.append(message)
        # Only the database transaction can authorize and journal a move.
        failed = bool(result.errors) and not candidate
        warning = "; ".join(result.warnings) or None
        diagnostic = "; ".join(result.errors) or f"{result.page_count} pages"
        level = "ERROR" if failed else "WARNING" if warning or candidate else "INFO"
        detail = f"{path.name}: {result.status.replace('_', ' ')} ({diagnostic})"
        if warning:
            detail += f" {warning}"
        return ProcessedItem(
            item_id=item_id,
            result=ItemResult.FAILED if failed else ItemResult.COMPLETED,
            before_state={"path": file_path},
            after_state=after,
            duration_ms=int((time.monotonic() - start) * 1000),
            warning_message=warning,
            error_message=diagnostic if failed else None,
            log_entries=[
                (
                    level,
                    detail,
                    {
                        "archive_status": archive_status,
                        "checksum_status": checksum,
                        "issue_id": tracked.get("issue_id"),
                        "library_file_id": item_data.get("library_file_id"),
                        "quarantine_blocked_reason": after.get("quarantine_blocked_reason"),
                    },
                )
            ],
        )

    def rollback_item(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        """Rollback restores a quarantined file from utility trash when needed."""
        item_id = str(item_data.get("id", "unknown") or "unknown")
        start = time.monotonic()
        try:
            before_state = item_data.get("before_state", {})
            after_state = item_data.get("after_state", {})
            if isinstance(before_state, str):
                before_state = json.loads(before_state)
            if isinstance(after_state, str):
                after_state = json.loads(after_state)

            if str(after_state.get("action", "report") or "report") != "quarantine":
                return ProcessedItem(
                    item_id=item_id,
                    result=ItemResult.COMPLETED,
                    duration_ms=int((time.monotonic() - start) * 1000),
                    log_entries=[("INFO", "Integrity metadata rolled back", {})],
                )

            from pullbox.utilities.executors.rollback_files import restore_item

            return restore_item(item_data, job_context, quarantine=True)
        except Exception as exc:
            return ProcessedItem(
                item_id=item_id,
                result=ItemResult.FAILED,
                duration_ms=int((time.monotonic() - start) * 1000),
                error_message=f"Rollback failed: {exc}",
                log_entries=[("ERROR", f"Rollback failed: {exc}", {})],
            )

    @staticmethod
    def _snapshot_library_file(library_file: Any) -> dict[str, Any]:
        return {
            "id": library_file.id,
            "file_path": library_file.file_path,
            "file_name": library_file.file_name,
            "file_size": library_file.file_size,
            "file_format": str(library_file.file_format),
            "file_hash": library_file.file_hash,
            "file_modified_at": (
                library_file.file_modified_at.isoformat()
                if library_file.file_modified_at is not None
                else None
            ),
            "match_confidence": str(library_file.match_confidence),
            "parsed_series": library_file.parsed_series,
            "parsed_issue_number": library_file.parsed_issue_number,
            "parsed_year": library_file.parsed_year,
            "parsed_publisher": library_file.parsed_publisher,
            "has_comicinfo": bool(library_file.has_comicinfo),
            "issue_id": library_file.issue_id,
            "library_root_id": library_file.library_root_id,
            "storage_mode": str(library_file.storage_mode),
            "source_signature": dict(library_file.source_signature or {}),
        }

    @staticmethod
    def _snapshot_issue(issue: Any) -> dict[str, Any]:
        return {
            "id": issue.id,
            "status": str(issue.status),
            "integrity_status": issue.integrity_status,
            "integrity_checked_at": issue.integrity_checked_at,
            "integrity_details": issue.integrity_details,
        }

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
        from pullbox.models.issue import Issue, IssueStatus
        from pullbox.models.library import LibraryFile
        from pullbox.utilities.executors.integrity_quarantine import quarantine
        from pullbox.utilities.executors.rollback_registration import registration

        after = dict(processed.after_state)
        file_id = item_data.get("library_file_id")
        if not after or file_id is None:
            return ApplyResult()
        path = item_data["file_path"]
        tracked = (job_context or {}).get("tracked_files", {}).get(path)
        move = (
            after.get("archive_status") == "corrupt"
            and job_config.get("corrupt_action") == "quarantine"
            and not after.get("quarantine_blocked_reason")
        )
        # SQLite must not flush the queue snapshot before the separate removal
        # reservation commits. The shared deletion service then owns the lock.
        with session.no_autoflush:
            file = await session.scalar(
                select(LibraryFile)
                .options(selectinload(LibraryFile.issue).selectinload(Issue.series))
                .where(LibraryFile.id == file_id)
                .execution_options(populate_existing=True)
            )
            if (
                not tracked
                or not file
                or file.file_path != path
                or tracked["library_file_id"] != file.id
                or tracked["issue_id"] != file.issue_id
                or tracked["storage_mode"] != file.storage_mode.value
                or not item_data.get("scan_stamp")
                or item_data["scan_stamp"]
                != integrity_receipts.scan_stamp(file, file.issue, tracked["expected_digest"])
                or (
                    after.get("fingerprint")
                    and _fingerprint(Path(path)) != tuple(after["fingerprint"])
                )
                or (after["status"] == "missing" and _fingerprint(Path(path)) is not None)
            ):
                raise ValidationError("File or library match changed. Run Integrity Check again.")
            issue = file.issue
            if not issue:
                if move:
                    raise ValidationError("This file has no verified issue owner.")
                return ApplyResult()

            before = {
                "path": path,
                "library_file_snapshot": self._snapshot_library_file(file),
                "registration": registration(file),
                "issue_snapshot": self._snapshot_issue(issue),
            }
            if move:
                await quarantine(
                    session,
                    file,
                    issue,
                    before,
                    after,
                    item_data.get("owner_proof"),
                    _resolve_effective_trash_directory(job_config.get("trash_folder")),
                )

        issue.integrity_status = after["status"]
        issue.integrity_checked_at = datetime.now(UTC).isoformat()
        before["checked_at"] = issue.integrity_checked_at
        issue.integrity_details = json.dumps(
            {
                "action": after["action"],
                "errors": after["errors"],
                "warnings": after["warnings"],
                "archive_status": after["archive_status"],
                "checksum_status": after["checksum_status"],
                "file_path": path,
                "page_count": after["page_count"],
                "trash_path": after.get("trash_path", ""),
            }
        )
        integrity_receipts.record(item, issue, before, after)
        if not move:
            return ApplyResult()

        payload = {}
        if job_config.get("requeue_search") and issue.status == IssueStatus.WANTED:
            payload = {"search_series_id": issue.series_id, "search_issue_id": issue.id}
        return ApplyResult(
            warning_increment=1,
            warning_message=f"Corrupt file quarantined: {Path(path).name}",
            extra_logs=[
                RuntimeLogEntry(
                    level="WARNING",
                    message="Quarantined verified corrupt file and removed its registration.",
                    file_path=path,
                    extra={
                        "action": "quarantine",
                        "trash_path": after["trash_path"],
                        "issue_id": issue.id,
                    },
                )
            ],
            post_commit_payload=payload,
        )

    @staticmethod
    async def apply_rollback_result(
        session: Any,
        item_data: dict[str, Any],
        processed: ProcessedItem,
    ) -> ApplyResult:
        from pullbox.utilities.executors.integrity_recovery import restore_integrity

        return await restore_integrity(session, item_data, processed)

    async def after_item_commit(
        self,
        item_data: dict[str, Any],
        processed: ProcessedItem,
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None,
        summary: JobRunSummary,
        apply_result: ApplyResult,
    ) -> list[RuntimeLogEntry]:
        search_series_id = apply_result.post_commit_payload.get("search_series_id")
        issue_id = apply_result.post_commit_payload.get("search_issue_id")
        if search_series_id is None or issue_id is None:
            return []

        _schedule_replacement_search(
            configured_level=str(summary.metadata.get("utility_log_level", "INFO")),
            job_id=str(summary.metadata.get("job_id", "")),
            item_id=str(item_data.get("id", "") or ""),
            file_path=str(item_data.get("file_path", "") or ""),
            series_id=int(search_series_id),
            issue_id=int(issue_id),
            worker_id=processed.worker_id,
            duration_ms=processed.duration_ms,
        )
        return [
            RuntimeLogEntry(
                level="INFO",
                message="Queued replacement search for wanted issue.",
                file_path=str(item_data.get("file_path", "") or ""),
                extra={"series_id": int(search_series_id), "issue_id": int(issue_id)},
            )
        ]


def _schedule_replacement_search(
    *,
    configured_level: str,
    job_id: str,
    item_id: str,
    file_path: str,
    series_id: int,
    issue_id: int,
    worker_id: int | None,
    duration_ms: int,
) -> None:
    async def _run() -> None:
        from pullbox.database import get_session_factory
        from pullbox.tasks.search_task import search_series_issues

        level = "INFO"
        message = "Replacement search finished."
        extra: dict[str, Any] = {"series_id": series_id, "issue_id": issue_id}
        try:
            result = await search_series_issues(series_id, replacement_issue_id=issue_id)
            extra["search_result"] = result
            message = (
                "Replacement search started "
                f"(wanted={result.get('wanted', 0)}, sent={result.get('sent', 0)}, "
                f"queued={result.get('queued', 0)})."
            )
        except Exception as exc:
            level = "WARNING"
            message = f"Replacement search could not be started: {exc}"
            extra["error"] = str(exc)

        factory = get_session_factory()
        async with factory() as session:
            persist_runtime_utility_log(
                session,
                configured_level=configured_level,
                job_id=job_id,
                item_id=item_id,
                level=level,
                message=message,
                file_path=file_path,
                extra=extra,
                worker_id=worker_id,
                duration_ms=duration_ms,
            )
            await session.commit()

    task = asyncio.create_task(_run())
    _background_search_tasks.add(task)
    task.add_done_callback(_background_search_tasks.discard)
