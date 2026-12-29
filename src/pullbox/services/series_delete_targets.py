"""Delete-target resolution helpers for series removal."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, LibraryRoot
from pullbox.models.series import Series
from pullbox.services.deletion_folders import folder_base, folder_ids, verified_folder

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession


_ARCHIVE_PROGRESS_PREFIX = "pullbox-archive-progress-"
_ARCHIVE_PROGRESS_SUFFIX = ".json"


@dataclass(frozen=True, slots=True)
class SeriesDeleteTarget:
    """Resolved filesystem cleanup target for one series delete action."""

    folder_paths: tuple[Path, ...]
    linked_file_count: int
    managed_file_count: int
    referenced_file_count: int


@dataclass(frozen=True, slots=True)
class SeriesDeleteContext:
    """UI-facing delete modal context for one or more series."""

    series_count: int
    linked_file_count: int
    managed_file_count: int
    referenced_file_count: int


def is_relative_to(path: Path, other: Path) -> bool:
    try:
        path.relative_to(other)
        return True
    except ValueError:
        return False


def trash_relative_path(source: Path, root: LibraryRoot | None) -> Path:
    if root is None:
        return Path(source.name)

    root_path = Path(root.path).expanduser().resolve(strict=False)
    if source == root_path or is_relative_to(source, root_path):
        return Path(root.name) / source.relative_to(root_path)
    return Path(source.name)


def path_exists_or_symlink(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def path_key(path: Path) -> str:
    return str(path.expanduser().resolve(strict=False)).rstrip("/")


def dedupe_existing_paths(paths: list[Path]) -> tuple[Path, ...]:
    seen: set[str] = set()
    resolved: list[Path] = []
    for path in paths:
        if not path_exists_or_symlink(path):
            continue
        key = path_key(path)
        if key in seen:
            continue
        seen.add(key)
        resolved.append(path)
    return tuple(resolved)


def is_archive_progress_artifact(path: Path) -> bool:
    return (
        path.is_file()
        and path.name.startswith(_ARCHIVE_PROGRESS_PREFIX)
        and path.name.endswith(_ARCHIVE_PROGRESS_SUFFIX)
    )


def reclaim_transient_series_folder(folder_path: Path) -> bool:
    """Remove a collision folder when it only contains leaked archive progress files."""
    if not folder_path.exists() or not folder_path.is_dir():
        return False

    children = list(folder_path.iterdir())
    if children and all(is_archive_progress_artifact(child) for child in children):
        shutil.rmtree(folder_path, ignore_errors=True)
        return True

    return False


async def resolve_delete_folder_paths(
    session: AsyncSession,
    series: Series,
    *,
    build_series_folder_name: Callable[[AsyncSession, Series], Awaitable[str | None]],
) -> tuple[Path, ...]:
    """Resolve likely series folders even when the stored series.path is stale."""
    stored = Path(series.path).expanduser() if series.path else None
    if stored and path_exists_or_symlink(stored):
        return (stored,)
    if series.library_root_id is None:
        return ()
    root = await session.get(LibraryRoot, series.library_root_id)
    if root is None:
        return ()
    root_path = Path(root.path).expanduser()
    if not root_path.is_dir():
        return ()

    expected_name = await build_series_folder_name(session, series)
    locations = [stored] if stored else []
    if expected_name:
        locations.append(root_path / expected_name)
    candidates: set[Path] = set()
    for location in locations:
        if not location.is_relative_to(root_path) or not location.parent.is_dir():
            continue
        if location.is_dir():
            candidates.add(location)
        base = folder_base(location)
        for child in location.parent.iterdir():
            if (
                child.name.startswith(".")
                or folder_base(child) != base
                or not folder_ids(child).series
            ):
                continue
            if (
                not child.is_symlink()
                and child.is_dir()
                and await verified_folder(session, child, series.id, inferred=True)
            ):
                candidates.add(child)
    # Multiple plausible folders are not permission to sweep all of them.
    return tuple(candidates) if len(candidates) == 1 else ()


async def infer_delete_folder_paths_from_linked_files(
    session: AsyncSession,
    *,
    series_id: int,
    root: LibraryRoot | None,
) -> tuple[Path, ...]:
    """Infer a removable series folder from the current linked file locations."""
    issue_ids_subq = select(Issue.id).where(Issue.series_id == series_id)
    result = await session.scalars(
        select(LibraryFile.file_path).where(
            LibraryFile.issue_id.in_(issue_ids_subq),
            LibraryFile.storage_mode == LibraryFileStorageMode.MANAGED,
        )
    )
    # A common ancestor may be an entire publisher. Never infer it from sibling paths.
    parents = {Path(name).expanduser().parent for name in result}
    if len(parents) != 1:
        return ()
    folder = parents.pop()
    if root is not None and not folder.is_relative_to(Path(root.path).expanduser()):
        return ()
    return dedupe_existing_paths([folder])


async def count_linked_existing_files_by_storage(
    session: AsyncSession,
    *,
    series_id: int,
) -> tuple[int, int]:
    """Count existing managed and referenced files included in a delete target."""
    issue_ids_subq = select(Issue.id).where(Issue.series_id == series_id)
    result = await session.execute(
        select(LibraryFile.file_path, LibraryFile.storage_mode).where(
            LibraryFile.issue_id.in_(issue_ids_subq) | LibraryFile.copy_issue_id.in_(issue_ids_subq)
        )
    )
    managed_count = 0
    referenced_count = 0
    for file_path_value, storage_mode in result.all():
        file_path = Path(file_path_value).expanduser()
        if not file_path.is_file():
            continue
        if storage_mode == LibraryFileStorageMode.REFERENCED:
            referenced_count += 1
        else:
            managed_count += 1
    return managed_count, referenced_count


async def build_series_delete_target(
    session: AsyncSession,
    series: Series,
    *,
    build_series_folder_name: Callable[[AsyncSession, Series], Awaitable[str | None]],
) -> SeriesDeleteTarget:
    """Resolve the actual delete target for one series."""
    folder_paths = await resolve_delete_folder_paths(
        session,
        series,
        build_series_folder_name=build_series_folder_name,
    )
    root = (
        await session.get(LibraryRoot, series.library_root_id)
        if series.library_root_id is not None
        else None
    )
    if not folder_paths:
        folder_paths = await infer_delete_folder_paths_from_linked_files(
            session,
            series_id=series.id,
            root=root,
        )
    managed_file_count, referenced_file_count = await count_linked_existing_files_by_storage(
        session,
        series_id=series.id,
    )
    return SeriesDeleteTarget(
        folder_paths=folder_paths,
        linked_file_count=managed_file_count + referenced_file_count,
        managed_file_count=managed_file_count,
        referenced_file_count=referenced_file_count,
    )


async def build_series_delete_context(
    session: AsyncSession,
    series_ids: list[int],
    *,
    target_builder: Callable[[AsyncSession, Series], Awaitable[SeriesDeleteTarget]],
) -> SeriesDeleteContext:
    """Build delete-modal UI state for one or more series."""
    linked_file_count = 0
    managed_file_count = 0
    referenced_file_count = 0
    loaded_count = 0

    for series_id in dict.fromkeys(series_ids):
        series = await session.get(Series, int(series_id))
        if series is None:
            continue
        target = await target_builder(session, series)
        linked_file_count += target.linked_file_count
        managed_file_count += target.managed_file_count
        referenced_file_count += target.referenced_file_count
        loaded_count += 1

    return SeriesDeleteContext(
        series_count=loaded_count,
        linked_file_count=linked_file_count,
        managed_file_count=managed_file_count,
        referenced_file_count=referenced_file_count,
    )
