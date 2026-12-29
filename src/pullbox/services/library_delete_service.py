"""Library browser delete helpers for file/folder/series cleanup."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload

from pullbox.core.exceptions import ValidationError
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, LibraryRoot
from pullbox.models.series import Series
from pullbox.services.deletion_folders import folder_base, folder_ids, verified_folder
from pullbox.services.issue_file_service import (
    mark_file_removed,
)
from pullbox.services.issue_file_service import (
    status_after_removal as _status_after_library_file_removed,
)
from pullbox.services.library_disposal import dispose_files
from pullbox.services.series_service import SeriesService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from pullbox.services.deletion_preview import DeleteReview


def _is_relative_to(path: Path, other: Path) -> bool:
    try:
        path.relative_to(other)
        return True
    except ValueError:
        return False


def _path_prefix(path: Path) -> str:
    return str(path).rstrip("/")


def _normalize_series_path(path_value: str | None) -> str | None:
    if not path_value:
        return None
    return str(Path(path_value).expanduser().resolve(strict=False)).rstrip("/")


async def _match_series_folder_record(
    session: AsyncSession, target: Path
) -> tuple[int, str] | None:
    """Resolve a folder target back to a series record, even if the stored path is stale."""
    normalized = _normalize_series_path(_path_prefix(target))
    rows = (
        await session.execute(
            select(Series.id, Series.title, Series.path).where(Series.path.is_not(None))
        )
    ).all()
    matches = [
        (sid, title or target.name)
        for sid, title, path in rows
        if _normalize_series_path(path) == normalized
    ]
    if len(matches) == 1 and not await verified_folder(
        session, target, matches[0][0], inferred=False
    ):
        raise ValidationError(
            "The folder's provider IDs could not be verified. Review the links on Series Details."
        )
    if not matches and not target.is_symlink() and folder_ids(target).series:
        base = folder_base(target)
        for sid, title, path in rows:
            if not path:
                continue
            stored = Path(path).expanduser()
            if folder_base(stored) != base or stored.exists() or stored.is_symlink():
                continue
            if await verified_folder(session, target, sid, inferred=True):
                matches.append((sid, title or target.name))
    if len(matches) > 1:
        raise ValidationError(
            "This folder is shared. Choose the edition to remove on Series Details."
        )
    return matches[0] if matches else None


@dataclass(slots=True)
class LibraryDeleteContext:
    """Delete metadata used by the Library browser UI."""

    mode: str
    trash_enabled: bool
    series_id: int | None = None
    series_title: str | None = None
    linked_file_count: int = 0
    tracked_file_count: int = 0
    tracked_series_count: int = 0
    managed_file_count: int = 0
    referenced_file_count: int = 0
    has_linked_issue: bool = False
    issue_status_after_delete: str | None = None
    issue_status_reason: str | None = None


@dataclass(slots=True)
class LibraryDeleteOutcome:
    """Delete outcome returned to the API layer."""

    kind: str
    mode: str
    source_path: str
    deleted_via_trash: bool
    result_path: str | None = None
    managed_files_deleted: int = 0
    referenced_files_detached: int = 0


async def _storage_mode_counts(
    session: AsyncSession,
    file_clause: ColumnElement[bool],
) -> tuple[int, int]:
    rows = (
        await session.execute(
            select(LibraryFile.storage_mode, func.count(LibraryFile.id))
            .where(file_clause)
            .group_by(LibraryFile.storage_mode)
        )
    ).all()
    counts = {storage_mode: int(count) for storage_mode, count in rows}
    return (
        counts.get(LibraryFileStorageMode.MANAGED, 0),
        counts.get(LibraryFileStorageMode.REFERENCED, 0),
    )


async def build_delete_context(
    session: AsyncSession,
    *,
    target: Path,
    kind: str,
    trash_enabled: bool,
) -> LibraryDeleteContext:
    """Describe how a library target should be deleted."""
    if kind == "root":
        return LibraryDeleteContext(mode="root", trash_enabled=False)

    prefix = _path_prefix(target)

    if kind == "folder":
        series_row = await _match_series_folder_record(session, target)
        if series_row is not None:
            series_id, series_title = int(series_row[0]), str(series_row[1] or target.name)
            linked_file_count = int(
                (
                    await session.execute(
                        select(func.count(LibraryFile.id)).where(
                            LibraryFile.issue_id.in_(
                                select(Issue.id).where(Issue.series_id == series_id)
                            )
                        )
                    )
                ).scalar_one()
            )
            issue_ids = select(Issue.id).where(Issue.series_id == series_id)
            managed_file_count, referenced_file_count = await _storage_mode_counts(
                session,
                LibraryFile.issue_id.in_(issue_ids),
            )
            return LibraryDeleteContext(
                mode="series",
                trash_enabled=trash_enabled,
                series_id=series_id,
                series_title=series_title,
                linked_file_count=linked_file_count,
                managed_file_count=managed_file_count,
                referenced_file_count=referenced_file_count,
            )

    file_clause = (
        LibraryFile.file_path == prefix
        if kind == "file"
        else or_(
            LibraryFile.file_path == prefix,
            LibraryFile.file_path.startswith(f"{prefix}/", autoescape=True),
        )
    )
    tracked_file_count = int(
        (await session.execute(select(func.count(LibraryFile.id)).where(file_clause))).scalar_one()
    )
    managed_file_count, referenced_file_count = await _storage_mode_counts(session, file_clause)

    tracked_series_count = 0
    if kind == "folder":
        tracked_series_count = int(
            (
                await session.execute(
                    select(func.count(Series.id)).where(
                        or_(
                            Series.path == prefix,
                            Series.path.startswith(f"{prefix}/", autoescape=True),
                        )
                    )
                )
            ).scalar_one()
        )

    has_linked_issue = False
    issue_status_after_delete: str | None = None
    issue_status_reason: str | None = None
    if kind == "file":
        tracked_file = (
            await session.execute(
                select(LibraryFile)
                .options(selectinload(LibraryFile.issue).selectinload(Issue.series))
                .where(LibraryFile.file_path == prefix)
            )
        ).scalar_one_or_none()
        if tracked_file is not None and tracked_file.issue is not None:
            has_linked_issue = True
            issue_status_after_delete = _status_after_library_file_removed(tracked_file.issue).value
            if tracked_file.issue.manual_skip:
                issue_status_reason = "manual_skip"
            elif tracked_file.issue.series is not None and tracked_file.issue.series.monitored:
                issue_status_reason = "series_monitored"
            else:
                issue_status_reason = "series_unmonitored"

    return LibraryDeleteContext(
        mode="file" if kind == "file" else "folder",
        trash_enabled=trash_enabled,
        tracked_file_count=tracked_file_count,
        tracked_series_count=tracked_series_count,
        managed_file_count=managed_file_count,
        referenced_file_count=referenced_file_count,
        has_linked_issue=has_linked_issue,
        issue_status_after_delete=issue_status_after_delete,
        issue_status_reason=issue_status_reason,
    )


async def delete_library_entry(
    session: AsyncSession,
    *,
    target: Path,
    root: LibraryRoot,
    kind: str,
    delete_context: LibraryDeleteContext,
    delete_files: bool = False,
    delete_folder: bool = False,
    trash_dir: Path | None = None,
    review: DeleteReview | None = None,
) -> LibraryDeleteOutcome:
    """Delete or trash a single library browser target and sync tracked DB state."""
    if kind == "root":
        raise ValidationError("Library roots cannot be deleted from the browser.")

    if delete_context.mode == "series":
        if delete_context.series_id is None:
            raise ValidationError("Tracked series information is missing for this folder.")
        result = await SeriesService.delete(
            session,
            delete_context.series_id,
            delete_files=True,
            delete_folder=True,
            trash_dir=trash_dir,
            folder_path_override=target,
            review=review,
        )
        return LibraryDeleteOutcome(
            kind=kind,
            mode="series",
            source_path=str(target),
            deleted_via_trash=result.trashed,
            managed_files_deleted=result.managed_files_deleted,
            referenced_files_detached=result.referenced_files_detached,
        )

    prefix = _path_prefix(target)
    file_clause = (
        LibraryFile.file_path == prefix
        if kind == "file"
        else or_(
            LibraryFile.file_path == prefix,
            LibraryFile.file_path.startswith(f"{prefix}/", autoescape=True),
        )
    )
    tracked_files = list(
        (
            await session.execute(
                select(LibraryFile)
                .options(selectinload(LibraryFile.issue).selectinload(Issue.series))
                .where(file_clause)
            )
        )
        .scalars()
        .all()
    )

    tracked_series: list[Series] = []
    if kind == "folder":
        tracked_series = list(
            (
                await session.execute(
                    select(Series).where(
                        or_(
                            Series.path == prefix,
                            Series.path.startswith(f"{prefix}/", autoescape=True),
                        )
                    )
                )
            )
            .scalars()
            .all()
        )

    managed_files = [
        library_file
        for library_file in tracked_files
        if library_file.storage_mode == LibraryFileStorageMode.MANAGED
    ]
    referenced_files = [
        library_file
        for library_file in tracked_files
        if library_file.storage_mode == LibraryFileStorageMode.REFERENCED
    ]

    if kind == "file" and not tracked_files:
        raise ValidationError(
            "No managed file checksum is available. Rescan the folder before deleting."
        )
    # Checksum receipt queries can refresh the file rows, expiring their relationships.
    linked_issues = [file.issue for file in tracked_files if file.issue is not None]
    removed = await dispose_files(
        session,
        tracked_files,
        trash=trash_dir,
        folders=[target] if kind == "folder" and not referenced_files else [],
        review=review,
    )
    result_path = removed.get(target)

    for issue in linked_issues:
        mark_file_removed(issue, status=review.issue_status if review else None)
    for library_file in tracked_files:
        await session.delete(library_file)

    if target in removed:
        for series in tracked_series:
            series.path = None

    return LibraryDeleteOutcome(
        kind=kind,
        mode=delete_context.mode,
        source_path=str(target),
        deleted_via_trash=bool(removed) and trash_dir is not None,
        result_path=str(result_path) if result_path is not None else None,
        managed_files_deleted=len(managed_files),
        referenced_files_detached=len(referenced_files),
    )
