"""Bind size exceptions to one managed file and advance only on verified writes."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.core.exceptions import ValidationError
from pullbox.models import LibraryFile
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication
from pullbox.models.library import LibraryFileStorageMode
from pullbox.services.library_mutation_coordination import lock_file_mutation_admission

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.archive_metadata_binding import (
        ArchiveMetadataBinding,
        ArchiveMetadataTarget,
    )
    from pullbox.services.archive_metadata_publication import ArchivePublicationPlan

KEY = "metadata_sync_size"
SHARED = "rescan_sync"


def size_receipt(
    file_id: int,
    root_id: int,
    root_path: str,
    path: str,
    series_id: int,
    issue_id: int,
    digest: str,
    limit: int,
    *,
    shared: bool,
) -> dict[str, int | str]:
    # Keep the original sync-only proof intact. A scope flag alone cannot expand it.
    fields = (file_id, root_id, root_path, path, series_id, issue_id, digest, limit)
    proof = hashlib.sha256(json.dumps((*fields, SHARED) if shared else fields).encode()).hexdigest()
    result: dict[str, int | str] = {"limit_bytes": limit, "proof": proof}
    if shared:
        result["scope"] = SHARED
    return result


def _receipt(
    target: ArchiveMetadataTarget, digest: str, limit: int, *, shared: bool = False
) -> dict[str, int | str]:
    binding = target.binding
    return size_receipt(
        binding.library_file_id,
        binding.library_root_id,
        binding.root_path,
        binding.file_path,
        binding.metadata.series.local_id,
        binding.metadata.issues[0].local_id,
        digest,
        limit,
        shared=shared,
    )


def approval_matches(
    file: LibraryFile, binding: ArchiveMetadataBinding, digest: str | None, limit: int
) -> bool:
    saved = (file.naming_snapshot or {}).get(KEY)
    return (
        file.storage_mode is LibraryFileStorageMode.MANAGED
        and digest is not None
        and file.file_hash == digest
        and binding.file_path.casefold().endswith(".cbz")
        and isinstance(saved, dict)
        and saved
        == size_receipt(
            binding.library_file_id,
            binding.library_root_id,
            binding.root_path,
            binding.file_path,
            binding.metadata.series.local_id,
            binding.metadata.issues[0].local_id,
            digest,
            limit,
            shared=saved.get("scope") == SHARED,
        )
    )


def _matches(file: LibraryFile, target: ArchiveMetadataTarget, digest: str, limit: int) -> bool:
    return approval_matches(file, target.binding, digest, limit)


async def require_conversion_approval(
    session: AsyncSession, binding: ArchiveMetadataBinding, digest: str, limit: int
) -> None:
    """Recheck the original authorization under the conversion publication lock."""
    file = await session.get(
        LibraryFile, binding.library_file_id, with_for_update=True, populate_existing=True
    )
    if not file or not approval_matches(file, binding, digest, limit):
        raise ValidationError("The file's size approval changed. Review the file before retrying.")


async def follow_repack(session: AsyncSession, file: LibraryFile, output_digest: str) -> None:
    """Move only an intact approval with a verified same-path replacement or rollback."""
    from pullbox.models import Issue, LibraryRoot

    saved = (file.naming_snapshot or {}).get(KEY)
    issue_id = file.issue_id
    if not isinstance(saved, dict) or not file.file_hash or issue_id is None:
        return
    limit = saved.get("limit_bytes")
    if type(limit) is not int or limit <= 0:
        return
    series_id = await session.scalar(select(Issue.series_id).where(Issue.id == issue_id))
    root = await session.get(LibraryRoot, file.library_root_id)
    if root is None or series_id is None:
        return

    def receipt(digest: str) -> dict[str, int | str]:
        return size_receipt(
            file.id,
            root.id,
            root.path,
            file.file_path,
            series_id,
            issue_id,
            digest,
            limit,
            shared=saved.get("scope") == SHARED,
        )

    if saved == receipt(file.file_hash):
        file.naming_snapshot = {**(file.naming_snapshot or {}), KEY: receipt(output_digest)}


def record_exemption(file: LibraryFile, plan: ArchivePublicationPlan) -> None:
    """Advance the receipt in the same transaction as the verified output hash."""
    snapshot = dict(file.naming_snapshot or {})
    previous = snapshot.pop(KEY, None)
    limit = plan.remember_sync_size_limit
    shared = plan.include_rescan
    if limit is None and previous is None:
        return
    if limit is None and isinstance(previous, dict) and plan.import_owner is None:
        prior = previous.get("limit_bytes")
        if (
            type(prior) is int
            and prior > 0
            and _matches(file, plan.target, plan.source_digest, prior)
        ):
            limit = prior
            shared = previous.get("scope") == SHARED
    if limit is not None:
        snapshot[KEY] = _receipt(plan.target, plan.output_digest, limit, shared=shared)
    file.naming_snapshot = snapshot


async def checked_sync_limit(
    file: LibraryFile, target: ArchiveMetadataTarget, review_key: str, limit: int
) -> int | None:
    """Only increase this operation's budget after checking the whole on-disk file."""
    from pullbox.core.archive_metadata import MAX_METADATA_BYTES
    from pullbox.services.archive_metadata_publication import verified_source_digest
    from pullbox.services.metadata_sync_size import measure_size_review

    if not file.file_hash or not _matches(file, target, file.file_hash, limit):
        return None
    review = await asyncio.to_thread(measure_size_review, target, review_key, limit)
    if not review or await verified_source_digest(target) != file.file_hash:
        return None
    return review.expanded_bytes + 2 * MAX_METADATA_BYTES


async def require_exemption(
    session: AsyncSession, plan: ArchivePublicationPlan, limit: int
) -> None:
    """A revocation or limit change during staging must prevent publication."""
    from pullbox.core.file_safety import get_archive_size_limit_bytes
    from pullbox.services.archive_metadata_publication import ArchivePublicationError

    if await get_archive_size_limit_bytes(session) != limit:
        raise ArchivePublicationError("approval_changed")
    if plan.remember_sync_size_limit is None:
        file = await session.get(
            LibraryFile, plan.target.binding.library_file_id, with_for_update=True
        )
        if not file or not _matches(file, plan.target, plan.source_digest, limit):
            raise ArchivePublicationError("approval_changed")


async def revoke(session: AsyncSession, issue_id: int, file_id: int) -> None:
    await lock_file_mutation_admission(session)
    file = await session.scalar(
        select(LibraryFile)
        .where(LibraryFile.id == file_id, LibraryFile.issue_id == issue_id)
        .with_for_update()
    )
    if not file or KEY not in (file.naming_snapshot or {}):
        raise ValueError("No size exemption is saved for this comic.")
    if await session.scalar(
        select(ArchiveMetadataPublication.id).where(
            ArchiveMetadataPublication.active_file_id == file_id
        )
    ):
        raise ValueError("A metadata write is finishing. Try again when it completes.")
    file.naming_snapshot = {key: value for key, value in file.naming_snapshot.items() if key != KEY}
