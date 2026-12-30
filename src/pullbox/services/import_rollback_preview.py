"""Read-only rollback planning and the registration checks shared with execution."""

from __future__ import annotations

import asyncio
import os
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from pullbox.core.exceptions import ConfigurationError, NotFoundError
from pullbox.core.library_file_ownership import build_file_identity_signature
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportJob,
    ImportJobAction,
    ImportJobActionStatus,
    ImportJobStatus,
)
from pullbox.models.library import LibraryFile, LibraryFileStorageMode
from pullbox.services.import_file_edit_history import EDIT_KEY

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class RollbackPreview:
    actions: int
    managed: int
    referenced: int
    unverified: int
    changed: int
    can_rollback: bool
    message: str


def registration_problem(
    action: ImportJobAction,
    library: LibraryFile | None,
    imported: ImportedFile | None,
    *,
    referenced: bool,
    signature: object,
) -> str | None:
    """An action's numeric ID alone never establishes ownership, even for a missing path."""
    data = action.payload
    expected_mode = (
        LibraryFileStorageMode.REFERENCED if referenced else LibraryFileStorageMode.MANAGED
    )
    before = data.get("issue_status_before_registration") or {}
    if (
        library is None
        or not isinstance(before, dict)
        or type(data.get("library_file_id")) is not int
        or library.id != data.get("library_file_id")
        or library.storage_mode != expected_mode
        or library.file_path != data.get("destination_path")
        or (before.get("issue_id") is not None and library.issue_id != before["issue_id"])
        or library.created_at > action.created_at
    ):
        return "unverified"
    if "imported_file_id" in data and (
        imported is None
        or imported.id != data["imported_file_id"]
        or imported.status != ImportedFileStatus.IMPORTED
        or imported.import_job_id != action.import_job_id
        or imported.library_file_id != library.id
        or imported.matched_issue_id != library.issue_id
    ):
        return "unverified"
    if imported and (imported.diagnostics or {}).get(EDIT_KEY):
        return "changed"
    if referenced:
        # Rolling back a reference never writes to, moves or deletes the original.
        return None if imported or before.get("issue_id") is not None else "unverified"
    if not isinstance(signature, dict) or not signature.get("content_digest"):
        return "unverified"
    # A paired metadata publication retains the original signature on the library
    # row. Its verified successor, not that older digest, describes the new bytes.
    current_digest = library.file_hash
    if not current_digest and "metadata_publication" not in data:
        current_digest = (library.source_signature or {}).get("content_digest")
    if current_digest and current_digest != signature["content_digest"]:
        return "changed"
    return None


def _check_paths(candidates: list[tuple[str, dict[str, Any], dict[str, Any]]]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for filename, expected, data in candidates:
        path = Path(filename)
        try:
            if path.is_symlink() or not path.is_absolute():
                counts["unverified"] += 1
                continue
            current = build_file_identity_signature(path)
        except (ConfigurationError, OSError, RuntimeError, ValueError):
            counts["unverified"] += 1
            continue
        if any(expected.get(k) != v for k, v in current.items()):
            counts["changed"] += 1
        elif data.get("transfer_method", "move") == "move" and os.path.lexists(
            data.get("original_source_path") or ""
        ):
            counts["unverified"] += 1
        else:
            counts["managed"] += 1
    return counts


async def preview_import_rollback(session: AsyncSession, job_id: int) -> RollbackPreview:
    """Bound memory and stat work to each batch. Execution still verifies full digests."""
    job = await session.get(ImportJob, job_id)
    if not job:
        raise NotFoundError("ImportJob", job_id)
    scope = (
        ImportJobAction.import_job_id == job_id,
        ImportJobAction.status == ImportJobActionStatus.COMPLETED,
    )
    total = int(await session.scalar(select(func.count(ImportJobAction.id)).where(*scope)) or 0)
    counts: Counter[str] = Counter()
    cursor = 0
    while True:
        actions = list(
            await session.scalars(
                select(ImportJobAction)
                .where(
                    *scope,
                    ImportJobAction.action_type == "library_file_registered",
                    ImportJobAction.id > cursor,
                )
                .order_by(ImportJobAction.id)
                .limit(250)
            )
        )
        if not actions:
            break
        cursor = actions[-1].id
        libraries = {
            row.id: row
            for row in await session.scalars(
                select(LibraryFile).where(
                    LibraryFile.id.in_(
                        [
                            a.payload["library_file_id"]
                            for a in actions
                            if type(a.payload.get("library_file_id")) is int
                        ]
                    )
                )
            )
        }
        imports = {
            row.id: row
            for row in await session.scalars(
                select(ImportedFile).where(
                    ImportedFile.import_job_id == job_id,
                    ImportedFile.id.in_(
                        [
                            a.payload["imported_file_id"]
                            for a in actions
                            if type(a.payload.get("imported_file_id")) is int
                        ]
                    ),
                )
            )
        }
        candidates: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        for action in actions:
            data = action.payload
            library_id = data.get("library_file_id")
            imported_id = data.get("imported_file_id")
            library = libraries.get(library_id) if type(library_id) is int else None
            imported = imports.get(imported_id) if type(imported_id) is int else None
            referenced = (
                data.get("storage_mode") == "referenced"
                or data.get("transfer_method") == "leave_in_place"
            )
            signature = data.get("destination_signature")
            if data.get("metadata_publication"):
                from pullbox.services.import_archive_publication import preview_successor_signature

                signature = await preview_successor_signature(session, action, library)
            problem = registration_problem(
                action, library, imported, referenced=referenced, signature=signature
            )
            if problem:
                counts[problem] += 1
            elif referenced:
                counts["referenced"] += 1
            elif isinstance(signature, dict):
                candidates.append((data["destination_path"], signature, data))
        counts.update(await asyncio.to_thread(_check_paths, candidates))
    blocked = counts["unverified"] + counts["changed"]
    eligible = (
        job.import_started_at is not None
        and job.status in {ImportJobStatus.COMPLETED, ImportJobStatus.FAILED}
        and not job.archived_at
    )
    if not total or not eligible:
        message = "This import has no available rollback actions."
    elif blocked:
        message = (
            f"Import #{job_id}. Changed files: {counts['changed']:,}. "
            f"Missing or unverified registrations: {counts['unverified']:,}. "
            "Review the original import and current library files. Nothing was changed."
        )
    else:
        message = (
            f"Undo import #{job_id}? Recorded actions: {total:,}. "
            f"Managed copies to remove or return: {counts['managed']:,}. "
            f"References to detach: {counts['referenced']:,}. "
            "Pullbox rechecks ownership and checksums "
            "before removing any managed copy."
        )
    return RollbackPreview(
        total,
        counts["managed"],
        counts["referenced"],
        counts["unverified"],
        counts["changed"],
        bool(eligible and total and not blocked),
        message,
    )
