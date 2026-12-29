"""Validate generated series folder labels without treating names as provider links."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind
from pullbox.core.naming_identity import NamingIds, naming_ids, without_tags
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile, LibraryFileStorageMode
from pullbox.services.naming_identity import naming_index

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession


def _label(path: Path) -> str:
    # Older collision suffixes predate the shared naming tokens.
    label = re.sub(r"\[metron-(?=\d+\])", "[met-", path.name, flags=re.I)
    return re.sub(r" \[([1-9]\d{0,9})\]$", r" [cv-\1]", label)


def folder_base(path: Path) -> tuple[Path, str]:
    return path.parent, " ".join(without_tags(_label(path)).split())


def folder_ids(path: Path) -> NamingIds:
    return naming_ids(_label(path))


async def verified_folder(db: AsyncSession, folder: Path, sid: int, *, inferred: bool) -> bool:
    ids = folder_ids(folder)
    if not ids.series:
        return not inferred
    index = await naming_index(db, [ids], series_ids=[sid])
    if index.conflict(ids, sid):
        return False
    known = index.saved.get((MetadataEntityKind.SERIES, sid), set())
    for ref in ids.series:
        if ref not in known and not (
            ref.namespace == IdentityNamespace.LOCG and index.parents.get(sid) == ref.external_id
        ):
            return False
    if inferred and not index.series_owners(ids):
        # A shared LOCG parent alone cannot distinguish a hardcover from its paperback.
        return bool(
            await db.scalar(
                select(LibraryFile.id)
                .join(Issue, Issue.id == LibraryFile.issue_id)
                .where(
                    Issue.series_id == sid,
                    LibraryFile.storage_mode == LibraryFileStorageMode.MANAGED,
                    LibraryFile.file_path.startswith(str(folder) + "/", autoescape=True),
                )
                .limit(1)
            )
        )
    return True
