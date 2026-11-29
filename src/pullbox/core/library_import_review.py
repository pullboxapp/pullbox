"""Bind a manual replacement decision to the library entry seen in preview."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.core.exceptions import ConfigurationError
from pullbox.models.library import LibraryFile, LibraryFileStorageMode

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class ImportTargetReviewError(ConfigurationError):
    """A reviewed replacement is stale or would change a protected source."""


def require_replaceable_target(file: LibraryFile | None) -> None:
    if file is not None and file.storage_mode == LibraryFileStorageMode.REFERENCED:
        raise ImportTargetReviewError(
            "This file is kept in place. Remove its library link before importing "
            "a separate copy. The original file was left unchanged."
        )


type _Target = tuple[int, int | None, str, LibraryFileStorageMode]


def _target(file: LibraryFile) -> _Target:
    return file.id, file.issue_id, file.file_path, file.storage_mode


def _target_version(target: _Target) -> str:
    try:
        stat = Path(target[2]).lstat()
        identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    except FileNotFoundError:
        identity = None
    except OSError as exc:
        raise ConfigurationError(
            "Cannot inspect the library file. Check its mount and permissions."
        ) from exc
    return hashlib.sha256(json.dumps((target, identity)).encode()).hexdigest()


async def import_target_version(file: LibraryFile | None) -> str:
    require_replaceable_target(file)
    return "unowned" if file is None else await asyncio.to_thread(_target_version, _target(file))


async def check_import_target(
    session: AsyncSession, issue_id: int, staged_file: LibraryFile | None, reviewed: str
) -> None:
    rows = (
        (
            await session.execute(
                select(
                    LibraryFile.id,
                    LibraryFile.issue_id,
                    LibraryFile.file_path,
                    LibraryFile.storage_mode,
                )
                .where(LibraryFile.issue_id == issue_id)
                .limit(2)
            )
        )
        .tuples()
        .all()
    )
    if (
        rows != ([_target(staged_file)] if staged_file else [])
        or await import_target_version(staged_file) != reviewed
    ):
        raise ImportTargetReviewError(
            "The library file changed after preview. Select the file again to review "
            "the current replacement. No files were replaced."
        )
