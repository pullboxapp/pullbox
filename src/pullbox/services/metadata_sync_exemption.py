"""Remember a size exception only across verified metadata writes to the same file."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.models import LibraryFile
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication
from pullbox.models.library import LibraryFileStorageMode
from pullbox.services.library_mutation_coordination import lock_file_mutation_admission

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.archive_metadata_binding import ArchiveMetadataTarget
    from pullbox.services.archive_metadata_publication import ArchivePublicationPlan

KEY = "metadata_sync_size"


def _receipt(target: ArchiveMetadataTarget, digest: str, limit: int) -> dict[str, int | str]:
    binding = target.binding
    scope = (
        binding.library_file_id,
        binding.library_root_id,
        binding.root_path,
        binding.file_path,
        binding.metadata.series.local_id,
        binding.metadata.issues[0].local_id,
        digest,
        limit,
    )
    return {"limit_bytes": limit, "proof": hashlib.sha256(json.dumps(scope).encode()).hexdigest()}


def _matches(file: LibraryFile, target: ArchiveMetadataTarget, digest: str, limit: int) -> bool:
    return (
        file.storage_mode is LibraryFileStorageMode.MANAGED
        and file.file_hash == digest
        and target.path.suffix.casefold() == ".cbz"
        and (file.naming_snapshot or {}).get(KEY) == _receipt(target, digest, limit)
    )


def record_exemption(file: LibraryFile, plan: ArchivePublicationPlan) -> None:
    """Advance the receipt in the same transaction as the verified output hash."""
    snapshot = dict(file.naming_snapshot or {})
    previous = snapshot.pop(KEY, None)
    limit = plan.remember_sync_size_limit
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
    if limit is not None:
        snapshot[KEY] = _receipt(plan.target, plan.output_digest, limit)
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
