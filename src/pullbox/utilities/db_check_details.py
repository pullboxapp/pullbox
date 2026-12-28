"""Preview and recheck changes to file registration details, never publication metadata."""

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any
from zipfile import BadZipFile

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from pullbox.core.exceptions import ConfigurationError
from pullbox.core.file_safety import (
    FileSafetyError,
    classify_resource_safety_exception,
    get_archive_size_limit_bytes,
    run_safety_checks,
)
from pullbox.core.library_file_ownership import build_file_identity_signature
from pullbox.models import Issue, LibraryFile, LibraryRoot
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication
from pullbox.services import db_check_continuity as continuity
from pullbox.services import db_check_service
from pullbox.services.db_check_files import Scope, proof, scan_scope
from pullbox.services.db_check_missing import DETAIL_FIELDS, file_details
from pullbox.services.file_variants import follow_verified_placement, placement
from pullbox.services.library_mutation_coordination import (
    lock_file_mutation_admission,
    require_no_archive_publication,
)
from pullbox.services.metadata_sync_size import measure_cbz
from pullbox.services.rescan_checksums import current_digest, digest_evidence
from pullbox.services.rescan_size import size_scope
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation
from pullbox.utilities.schemas import DBCheckPreviewFinding

_LABELS = {
    "file_name": "Filename",
    "file_size": "File size",
    "page_count": "File page count",
    "file_modified_at": "Modified time",
    "file_format": "File format",
    "parsed_series": "Series",
    "parsed_issue_number": "Issue number",
    "parsed_year": "Year",
    "parsed_publisher": "Publisher",
    "has_comicinfo": "ComicInfo.xml present",
}
_CHANGED = "The file or its registration changed. Run DB Check preview again."


def _safe_size(path: Path, signature: dict[str, Any], limit: int, approved: bool) -> bool | None:
    """True means an exact shared approval was needed, None means size review is required."""
    try:
        run_safety_checks(path, block_dangerous=True, max_archive_size=limit)
    except FileSafetyError as exc:
        reason = classify_resource_safety_exception(exc)
        if not reason or reason.kind != "archive_decompressed_size":
            raise
        if not approved:
            return None
        expanded = measure_cbz(path, signature["device"], signature["inode"], limit)
        if not expanded:
            raise
        run_safety_checks(path, block_dangerous=True, max_archive_size=expanded)
        return True
    return False


def _finding(file: LibraryFile, status: str, message: str, **extra: Any) -> DBCheckPreviewFinding:
    action = "reindex" if status == "ready" else "skip"
    return DBCheckPreviewFinding(
        finding_id=f"reindex-{file.id}",
        check_type="reindex",
        record_type="library_file",
        record_id=file.id,
        file_path=file.file_path,
        description=message,
        suggested_action=action,
        allowed_actions=["reindex", "skip"] if action == "reindex" else ["skip"],
        context=dict(status=status, **extra),
    )


async def _inspect(
    scope: Scope,
    file: LibraryFile,
    issue: Issue | None,
    root: LibraryRoot,
    digest: str | None,
    limit: int,
) -> tuple[DBCheckPreviewFinding, LibraryFile | None]:
    path = Path(file.file_path)
    if not scope.safe(path) or not path.is_file():
        return _finding(
            file, "unavailable", "File unavailable. Check its path and library mount."
        ), None
    if not digest:
        return _finding(
            file, "missing_checksum", "No trusted checksum. Review the copy in Reconcile metadata."
        ), None
    signature = await asyncio.to_thread(proof, path)
    if not signature:
        return _finding(file, "unsafe", "Cannot verify this file. Run Integrity Check."), None
    if signature["content_digest"] != digest:
        return _finding(
            file, "checksum_mismatch", "Checksum mismatch. Review this file in Integrity Check."
        ), None
    approval = size_scope(file, issue, root, digest, limit) if issue else None
    try:
        shared = await asyncio.to_thread(
            _safe_size, path, signature, limit, bool(approval and approval["approved"])
        )
        if shared is None:
            return _finding(
                file,
                "oversized",
                "Archive exceeds the size limit. Review this file in Rescan folder.",
                series_id=issue.series_id if issue else None,
            ), None
        proposed = LibraryFile(file_path=file.file_path)
        ok = await db_check_service.refresh_library_file_metadata(proposed, enabled_roots=[])
        if not ok or not proposed.page_count:
            return _finding(
                file, "unsafe", "Cannot verify archive pages. Run Integrity Check."
            ), None
        if not scope.safe(path) or any(
            signature.get(k) != v for k, v in build_file_identity_signature(path).items()
        ):
            return _finding(file, "changed", _CHANGED), None
    except (ConfigurationError, FileSafetyError, ValueError, OSError, BadZipFile):
        return _finding(file, "unsafe", "Archive failed safety checks. Run Integrity Check."), None
    before, after = file_details(file), file_details(proposed)
    changes = [_LABELS[k] for k in DETAIL_FIELDS if before[k] != after[k]]
    if not changes:
        return _finding(file, "current", "File details already current."), None
    # Bind the preview to the old and new values; never use client values for writes.
    evidence = (
        scope.root,
        str(scope.folder),
        file.id,
        file.file_path,
        placement(file),
        file.storage_mode,
        file.issue_id,
        file.copy_issue_id,
        digest,
        limit,
        approval if shared else None,
        before,
        after,
    )
    token = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
    note = " Using shared size approval." if shared else ""
    return _finding(
        file, "ready", "Update: " + ", ".join(changes) + "." + note, review=token
    ), proposed


async def preview_details(
    db: AsyncSession, scope: Scope, files: list[LibraryFile]
) -> list[DBCheckPreviewFinding]:
    selected = [
        f
        for f in files
        if f.library_root_id == scope.root["id"] and scope.includes(Path(f.file_path))
    ]
    if not selected:
        return []
    root = await db.get(LibraryRoot, scope.root["id"])
    if not root:
        return []
    limit = await get_archive_size_limit_bytes(db)
    digests, _ = await digest_evidence(db, selected)
    eligible = [f.issue_id for f in selected if f.issue_id]
    owners = {}
    for n in range(0, len(eligible), 400):
        for issue in await db.scalars(
            select(Issue)
            .options(load_only(Issue.id, Issue.series_id, Issue.status))
            .where(Issue.id.in_(eligible[n : n + 400]))
        ):
            owners[issue.id] = issue
    proofs = await continuity.bindings(
        db, (owner for f in selected if (owner := f.issue_id or f.copy_issue_id))
    )
    results: list[DBCheckPreviewFinding] = []
    # Limit concurrent archive reads. The session stays on this task, never in a worker.
    for n in range(0, len(selected), 3):
        batch = await asyncio.gather(
            *(
                _inspect(scope, f, owners.get(f.issue_id or 0), root, digests[f.id], limit)
                for f in selected[n : n + 3]
            )
        )
        for file, (row, proposed) in zip(selected[n : n + 3], batch, strict=True):
            if proposed:
                iid = file.issue_id or file.copy_issue_id
                if iid and iid not in proofs:
                    row = _finding(file, "changed", _CHANGED)
                else:
                    row.context["continuity"] = continuity.stamp(proofs, [iid] if iid else [])
            results.append(row)
    return results


async def apply_details(
    db: AsyncSession, scope: Scope, item: dict[str, Any], receipt: dict[str, Any]
) -> str | None:
    if item.get("record_type") != "library_file" or type(item.get("record_id")) is not int:
        return _CHANGED
    file = await db.get(LibraryFile, item["record_id"], populate_existing=True)
    root = await db.get(LibraryRoot, scope.root["id"], populate_existing=True)
    if (
        not root
        or not file
        or file.library_root_id != root.id
        or file.file_path != item.get("file_path")
    ):
        return _CHANGED
    if await db.scalar(
        select(ArchiveMetadataPublication.id).where(
            ArchiveMetadataPublication.active_file_id == file.id
        )
    ):
        return "A metadata write is in progress. Run preview again once it finishes."
    issue = await db.get(Issue, file.issue_id, populate_existing=True) if file.issue_id else None
    digest = await current_digest(db, file)
    path = Path(file.file_path)
    if not scope.safe(path):
        return _CHANGED
    signature = build_file_identity_signature(path)
    limit = await get_archive_size_limit_bytes(db)
    finding, proposed = await _inspect(scope, file, issue, root, digest, limit)
    if not proposed:
        return finding.description
    submitted = item.get("context") or {}
    if not isinstance(submitted, dict) or submitted.get("review") != finding.context["review"]:
        return _CHANGED
    # Do not hold the file mutation lock while reading or hashing the archive.
    version = file.updated_at
    await lock_file_mutation_admission(db)
    await ensure_no_active_import_file_mutation(db)
    await require_no_archive_publication(db, path, include_descendants=False)
    file = await db.get(
        LibraryFile, item["record_id"], populate_existing=True, with_for_update=True
    )
    if (
        not file
        or file.updated_at != version
        or file.file_path != str(path)
        or await scan_scope(db, str(scope.folder)) != scope
        or not scope.safe(path)
        or await get_archive_size_limit_bytes(db) != limit
        or build_file_identity_signature(path) != signature
    ):
        return _CHANGED
    iid = file.issue_id or file.copy_issue_id
    ids = [iid] if iid else []
    finding.context["continuity"] = continuity.stamp(await continuity.bindings(db, ids), ids)
    if finding.context != submitted:
        return _CHANGED
    previous = placement(file)
    receipt.update(details=file_details(file), path=file.file_path, digest=digest, file_id=file.id)
    for name in DETAIL_FIELDS:
        setattr(file, name, getattr(proposed, name))
    await follow_verified_placement(db, file, previous)
    receipt.update(after=file_details(file), placement=placement(file))
    await continuity.remember(db, receipt, ids)
    return None
