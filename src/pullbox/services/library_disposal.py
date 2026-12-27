"""Shared preflight and disk operations for managed library deletions."""

from __future__ import annotations

import asyncio
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import or_, select

from pullbox.core.exceptions import ConfigurationError, ValidationError
from pullbox.core.library_file_ownership import build_managed_placement_signature
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, LibraryRoot
from pullbox.models.series import Series
from pullbox.models.story_arc import StoryArcPlacement
from pullbox.services.library_mutation_coordination import (
    finish_short_mutation,
    lock_file_mutation_admission,
    require_no_archive_publication,
)
from pullbox.services.rescan_checksums import digest_evidence
from pullbox.services.series_delete_targets import trash_relative_path
from pullbox.utilities.settings import move_path_to_utility_trash

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

_CHANGED = "The selected file changed during checksum verification. Review it before deleting."
_ARCHIVES = {".cbz", ".cbr", ".cb7", ".cbt", ".zip", ".rar", ".7z", ".tar", ".pdf", ".epub"}


@dataclass(frozen=True)
class VerifiedFile:
    path: Path
    issue_id: int | None
    root_id: int
    checksum: str | None
    stamp: tuple[int, ...] | None


def _stamp(path: Path) -> tuple[int, ...] | None:
    if not path.is_absolute() or path.parent.resolve() != path.parent:
        raise ValidationError(
            "Check the file location and remove any directory links before deleting."
        )
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValidationError(
            "Only regular managed files can be deleted. Check for symbolic links."
        )
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _verify(path: Path, expected: str | None, root: str) -> tuple[int, ...] | None:
    before = _stamp(path)
    if before is None:
        return None
    if not path.is_relative_to(Path(root).resolve()):
        raise ValidationError("The file is outside its registered library root.")
    if not expected:
        raise ValidationError(
            f"{path.name} has no verified checksum. Use Utilities > Reconcile metadata > "
            "Legacy file checksums before deleting it."
        )
    if (
        build_managed_placement_signature(path)["content_digest"] != expected
        or _stamp(path) != before
    ):
        raise ValidationError(
            f"{path.name}: checksum mismatch. Review the file before deleting it."
        )
    return before


async def verify_files(
    session: AsyncSession, files: Sequence[LibraryFile]
) -> dict[int, VerifiedFile]:
    """Hash all selected managed files before taking the short file-mutation lock."""
    managed = [f for f in files if f.storage_mode == LibraryFileStorageMode.MANAGED]
    if not managed:
        return {}
    roots = dict(
        (
            await session.execute(
                select(LibraryRoot.id, LibraryRoot.path).where(
                    LibraryRoot.id.in_({f.library_root_id for f in managed})
                )
            )
        )
        .tuples()
        .all()
    )
    digests, _ = await digest_evidence(session, managed)
    verified = {}
    for file in managed:
        path = Path(file.file_path)
        expected = digests[file.id]
        try:
            stamp = await asyncio.to_thread(_verify, path, expected, roots[file.library_root_id])
        except (OSError, ConfigurationError) as exc:
            raise ValidationError(
                f"Could not verify the checksum of {path.name}. Check the file and permissions."
            ) from exc
        verified[file.id] = VerifiedFile(path, file.issue_id, file.library_root_id, expected, stamp)
    return verified


async def _exclusive_folder(
    session: AsyncSession, folder: Path, files: set[int], series_id: int | None
) -> bool:
    """Never take a sibling edition, a reference, a nested root or an arc copy."""
    prefix = str(folder)
    if not await session.scalar(
        select(LibraryRoot.id)
        .where(LibraryRoot.path.in_([str(p) for p in folder.parents]))
        .limit(1)
    ):
        return False
    for column, exclusion in (
        (LibraryFile.file_path, LibraryFile.id.not_in(files)),
        (LibraryRoot.path, LibraryRoot.id.is_not(None)),
        (StoryArcPlacement.placement_path, StoryArcPlacement.id.is_not(None)),
        (Series.path, Series.id != series_id if series_id is not None else Series.id.is_(None)),
    ):
        if await session.scalar(
            select(column)
            .where(
                exclusion, or_(column == prefix, column.startswith(prefix + "/", autoescape=True))
            )
            .limit(1)
        ):
            return False
    return True


def _check_directory(folder: Path, managed: set[Path]) -> bool:
    if (
        not folder.is_absolute()
        or folder.name in ("", "..")
        or folder.parent.resolve() != folder.parent
    ):
        raise ValidationError("The selected folder is not a safe library location.")
    if folder.is_symlink():
        return True
    if not stat.S_ISDIR(folder.lstat().st_mode):
        raise ValidationError("The selected folder is no longer a directory.")

    def fail(error: OSError) -> None:
        raise error

    for base, directories, names in folder.walk(on_error=fail):
        if any((base / name).is_mount() for name in directories):
            return False
        for name in names:
            path = base / name
            if path.suffix.lower() in _ARCHIVES and path not in managed:
                return False
    return True


def delete_path_permanently(target: Path) -> None:
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.is_dir():
        shutil.rmtree(target)
    else:
        raise ValidationError("Selected library item no longer exists on disk.")


def _dispose(
    proofs: list[VerifiedFile], folders: list[Path], root: LibraryRoot | None, trash: Path | None
) -> dict[Path, Path | None]:
    removed: dict[Path, Path | None] = {}
    paths = {p.path: p.stamp for p in proofs if p.stamp is not None}
    try:
        selected: list[Path] = []
        for folder in sorted(folders, key=lambda p: len(p.parts)):
            if any(folder.is_relative_to(parent) for parent in selected):
                continue
            if root and not folder.is_relative_to(Path(root.path).resolve()):
                continue
            if trash and trash.is_relative_to(folder):
                continue
            if _check_directory(folder, set(paths)):
                selected.append(folder)
        for proof in proofs:
            if _stamp(proof.path) != proof.stamp:
                raise ValidationError(_CHANGED)
        for target in [*selected, *sorted(paths)]:
            if target in paths and any(target.is_relative_to(parent) for parent in selected):
                continue
            if target in paths and _stamp(target) != paths[target]:
                raise ValidationError(_CHANGED)
            if trash is not None:
                removed[target] = move_path_to_utility_trash(
                    target, trash, relative_path=trash_relative_path(target, root)
                )
            elif target in paths:
                target.unlink()
                removed[target] = None
            else:
                delete_path_permanently(target)
                removed[target] = None
    except FileExistsError as exc:
        raise ValidationError(str(exc)) from exc
    except (OSError, ValueError) as exc:
        action = "move to Trash" if trash is not None else "delete"
        raise ValidationError(
            f"Could not {action}. Check the file and folder permissions before retrying."
        ) from exc
    return removed


async def dispose_files(
    session: AsyncSession,
    files: Sequence[LibraryFile],
    *,
    root: LibraryRoot | None,
    trash: Path | None,
    folders: Sequence[Path] = (),
    series_id: int | None = None,
    verified: dict[int, VerifiedFile] | None = None,
) -> dict[Path, Path | None]:
    """Recheck ownership under the shared lock, then remove only the verified paths."""
    if verified is None:
        verified = await verify_files(session, files)
    await lock_file_mutation_admission(session)
    ids = {f.id for f in files if f.storage_mode == LibraryFileStorageMode.MANAGED}
    if not ids.issubset(verified):
        raise ValidationError(_CHANGED)
    if ids:
        current = (
            await session.scalars(
                select(LibraryFile)
                .where(LibraryFile.id.in_(ids))
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).all()
        digests, _ = await digest_evidence(session, current)
        if len(current) != len(ids):
            raise ValidationError(_CHANGED)
        for file in current:
            proof = verified[file.id]
            if (
                file.storage_mode != LibraryFileStorageMode.MANAGED
                or file.file_path != str(proof.path)
                or file.issue_id != proof.issue_id
                or file.library_root_id != proof.root_id
                or digests[file.id] != proof.checksum
            ):
                raise ValidationError(_CHANGED)
    proofs = [verified[i] for i in ids]
    exclusive = [
        folder for folder in folders if await _exclusive_folder(session, folder, ids, series_id)
    ]
    if exclusive or proofs:
        await require_no_archive_publication(
            session, *exclusive, *(p.path for p in proofs), include_descendants=bool(exclusive)
        )
    return await finish_short_mutation(
        asyncio.create_task(asyncio.to_thread(_dispose, proofs, exclusive, root, trash))
    )
