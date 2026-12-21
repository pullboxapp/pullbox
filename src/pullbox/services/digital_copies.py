"""Additional digital copies are read-only references, not acquisition targets."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from pullbox.config import get_settings
from pullbox.core.archive import ArchiveError
from pullbox.core.archive_format import archive_format
from pullbox.core.archive_metadata import original_documents
from pullbox.core.exceptions import ConfigurationError
from pullbox.core.file_safety import (
    FileSafetyError,
    get_allowed_extensions,
    get_archive_size_limit_bytes,
    is_dangerous_file_blocking_enabled,
    run_safety_checks,
)
from pullbox.core.library_file_ownership import resolve_referenced_library_root
from pullbox.core.page_sources import PageSourceError, ReaderResourceLimits, open_page_source
from pullbox.models import Issue, LibraryFile, LibraryRoot
from pullbox.models.issue import IssueStatus
from pullbox.models.library import FileFormat, LibraryFileStorageMode, MatchConfidence
from pullbox.models.story_arc import StoryArcPlacement
from pullbox.services.file_variants import placement
from pullbox.services.library_mutation_coordination import (
    lock_file_mutation_admission,
    require_no_archive_publication,
)
from pullbox.services.manual_import_identity import (
    ManualIssueImportError,
    check_manual_import_identity,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


# Keep registration internal until multiple-copy ownership is released.
REGISTRATION_ENABLED = False


async def registration_roots(db: AsyncSession) -> list[str]:
    if not REGISTRATION_ENABLED:
        return []
    return list(
        await db.scalars(
            select(LibraryRoot.path)
            .where(
                LibraryRoot.enabled.is_(True),
                LibraryRoot.allow_referenced_registrations.is_(True),
            )
            .order_by(LibraryRoot.id)
        )
    )


class CopyError(Exception):
    """Expected, operator-actionable failure to register or unlink a copy."""


async def _inspect_target(db: AsyncSession, path: Path) -> tuple[int, dict[str, int | str]]:
    if not path.is_absolute() or len(path.name) > 500 or any(p.startswith(".") for p in path.parts):
        raise CopyError("Choose a comic file in a library folder.")
    roots = (await db.scalars(select(LibraryRoot).execution_options(populate_existing=True))).all()
    # A more restrictive nested root must not be bypassed through its parent.
    root = max(
        (r for r in roots if path.is_relative_to(r.path)), key=lambda r: len(r.path), default=None
    )
    if not root or not root.enabled or not root.allow_referenced_registrations:
        raise CopyError("Choose a library folder that allows files to be kept in place.")
    try:
        _, resolved, signature = await resolve_referenced_library_root(db, path, root.id)
        if resolved != path or resolved.stat().st_nlink != 1:
            raise CopyError("Choose the original file, not a link.")
    except (ConfigurationError, OSError, ValueError) as exc:
        raise CopyError("The file is unavailable or outside the selected library folder.") from exc
    if (
        await db.scalar(select(LibraryFile.id).where(LibraryFile.file_path == str(resolved)))
        is not None
    ):
        raise CopyError("That file is already in the library. Choose another file.")
    if (
        await db.scalar(
            select(StoryArcPlacement.id).where(StoryArcPlacement.placement_path == str(resolved))
        )
        is not None
    ):
        raise CopyError("Choose a separate file, not a story arc copy.")
    return root.id, signature


def _inspect_comic(
    path: Path, block: bool, limit: int
) -> tuple[FileFormat, int, dict[str, str] | None]:
    run_safety_checks(path, block_dangerous=block, max_archive_size=limit)
    fmt = FileFormat(archive_format(path))
    source = open_page_source(
        path, declared_format=fmt, limits=ReaderResourceLimits.from_settings(get_settings())
    )
    source.read_page(0)
    return fmt, len(source.pages), original_documents(path, max_solid_scan_bytes=limit)


async def add(db: AsyncSession, iid: int, primary_id: int, file_path: str) -> LibraryFile:
    """Register in place. Never move, rename, rewrite or promote a user's extra file."""
    path = Path(file_path)
    issue = await db.get(Issue, iid)
    if (
        not issue
        or issue.status != IssueStatus.OWNED
        or not await db.scalar(
            select(LibraryFile.id).where(LibraryFile.issue_id == iid, LibraryFile.id == primary_id)
        )
    ):
        raise CopyError("The primary file changed. Reload the issue and try again.")
    if path.suffix.lower() not in await get_allowed_extensions(db):
        raise CopyError("Choose an allowed comic file format.")
    root_id, signature = await _inspect_target(db, path)
    try:
        fmt, pages, originals = await asyncio.to_thread(
            _inspect_comic,
            path,
            await is_dangerous_file_blocking_enabled(db),
            await get_archive_size_limit_bytes(db),
        )
        await check_manual_import_identity(db, issue, path)
    except ManualIssueImportError as exc:
        raise CopyError(exc.detail) from exc
    except (
        PageSourceError,
        FileSafetyError,
        ConfigurationError,
        ArchiveError,
        OSError,
        ValueError,
    ) as exc:
        raise CopyError(
            "This comic failed the file safety or readability checks. Choose another file."
        ) from exc

    await lock_file_mutation_admission(db)
    await require_no_archive_publication(db, path, include_descendants=False)
    status = await db.scalar(select(Issue.status).where(Issue.id == iid).with_for_update())
    primaries = (
        await db.scalars(
            select(LibraryFile.id).where(LibraryFile.issue_id == iid).with_for_update()
        )
    ).all()
    if status != IssueStatus.OWNED or list(primaries) != [primary_id]:
        raise CopyError("The primary file changed. Reload the issue and try again.")
    if await _inspect_target(db, path) != (root_id, signature):
        raise CopyError("The file changed during inspection. Choose it again.")
    file = LibraryFile(
        file_path=str(path),
        file_name=path.name,
        file_format=fmt,
        page_count=pages,
        file_size=int(signature["size"]),
        file_modified_at=datetime.fromtimestamp(int(signature["mtime_ns"]) / 1e9, UTC),
        library_root_id=root_id,
        copy_issue_id=iid,
        match_confidence=MatchConfidence.MANUAL,
        storage_mode=LibraryFileStorageMode.REFERENCED,
        source_signature=signature,
        original_metadata=originals,
        has_comicinfo=bool(originals and "ComicInfo.xml" in originals),
    )
    db.add(file)
    try:
        await db.flush()
    except IntegrityError as exc:
        raise CopyError("The file registration changed. Reload the issue and try again.") from exc
    return file


async def unlink(db: AsyncSession, iid: int, fid: int, revision: str) -> None:
    """Remove only the reviewed reference. A missing file must still be unlinkable."""
    await lock_file_mutation_admission(db)
    file = await db.scalar(
        select(LibraryFile)
        .where(
            LibraryFile.copy_issue_id == iid,
            LibraryFile.id == fid,
            LibraryFile.issue_id.is_(None),
            LibraryFile.storage_mode == LibraryFileStorageMode.REFERENCED,
        )
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if not file or placement(file) != revision:
        raise CopyError("This copy changed. Reload the issue and try again.")
    await db.delete(file)
    await db.flush()
