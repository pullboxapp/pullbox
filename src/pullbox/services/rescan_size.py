"""File-specific size reviews for registered managed comics. Never trust a client path."""

from __future__ import annotations

import hashlib
import json
import re
from typing import TYPE_CHECKING, Any
from zipfile import BadZipFile

from sqlalchemy import select

from pullbox.core.file_safety import get_archive_size_limit_bytes
from pullbox.core.library_file_ownership import build_managed_placement_signature
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication
from pullbox.models.issue import IssueStatus
from pullbox.models.library import FileFormat, LibraryFileStorageMode
from pullbox.services.metadata_sync_exemption import KEY, size_receipt
from pullbox.services.metadata_sync_size import measure_cbz

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.issue import Issue
    from pullbox.models.library import LibraryFile, LibraryRoot

STALE = "This size review is no longer current. Rescan the folder and review the file again."


def size_scope(
    file: LibraryFile, issue: Issue, root: LibraryRoot | None, digest: str | None, limit: int
) -> dict[str, Any] | None:
    if (
        not root
        or not root.enabled
        or not root.allow_managed_writes
        or root.id != file.library_root_id
        or issue.status != IssueStatus.OWNED
        or file.issue_id != issue.id
        or file.storage_mode != LibraryFileStorageMode.MANAGED
        or file.file_format != FileFormat.CBZ
        or not digest
        or not re.fullmatch("[0-9a-f]{64}", digest)
    ):
        return None
    args = (file.id, root.id, root.path, file.file_path, issue.series_id, issue.id, digest, limit)
    shared = size_receipt(*args, shared=True)
    saved = (file.naming_snapshot or {}).get(KEY)
    return {
        "file_id": file.id,
        "root_id": root.id,
        "limit_bytes": limit,
        "shared": shared,
        "approved": saved == shared and file.file_hash == digest,
        "sync_only": bool(saved and saved == size_receipt(*args, shared=False)),
    }


def inspect_size(
    path: Path,
    signature: dict[str, int | str],
    record: dict[str, Any],
    root_id: int,
) -> tuple[dict[str, Any], dict[str, int | str]] | None:
    """Inspect the ZIP directory and prove the same copy before any over-limit reads."""
    scope = record.get("size_scope")
    if not scope or scope["root_id"] != root_id or record["path"] != str(path):
        return None
    try:
        expanded = measure_cbz(
            path, int(signature["device"]), int(signature["inode"]), scope["limit_bytes"]
        )
    except BadZipFile:
        return None
    if expanded is None:
        return None
    proof = build_managed_placement_signature(path)
    if (
        any(proof[k] != v for k, v in signature.items())
        or proof["content_digest"] != record["digest"]
    ):
        raise ValueError("The file checksum changed. Review the copy through Import.")
    key = hashlib.sha256(
        json.dumps([scope, signature, expanded], sort_keys=True).encode()
    ).hexdigest()
    return {
        "file_id": record["id"],
        "limit_bytes": scope["limit_bytes"],
        "expanded_bytes": expanded,
        "sync_only": scope["sync_only"],
        "review_key": key,
    }, proof


async def validate_size_use(
    session: AsyncSession,
    file: LibraryFile,
    issue: Issue,
    root: LibraryRoot,
    item: dict[str, Any],
    *,
    remember: bool,
) -> bool:
    """Recheck under the registration lock. Never extend an approval to a replacement."""
    limit = await get_archive_size_limit_bytes(session)
    scope = size_scope(file, issue, root, item["registered_digest"], limit)
    if (
        not scope
        or scope != item["size_check"]
        or await session.scalar(
            select(ArchiveMetadataPublication.id)
            .where(ArchiveMetadataPublication.active_file_id == file.id)
            .limit(1)
        )
        is not None
    ):
        return False
    if remember:
        # An older managed copy can have only the verified placement checksum.
        file.file_hash = item["registered_digest"]
        file.naming_snapshot = {**(file.naming_snapshot or {}), KEY: scope["shared"]}
    return True
