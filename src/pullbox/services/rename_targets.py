"""Path and ownership checks shared by rename previews and publication."""

from __future__ import annotations

import os
import stat
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.core.exceptions import ValidationError
from pullbox.models.library import LibraryRoot

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession


def path_key(path: Path) -> str:
    return unicodedata.normalize("NFC", str(path)).casefold()


def rename_identity(path: Path) -> dict[str, int]:
    info = path.lstat()
    identity = {"device": info.st_dev, "inode": info.st_ino}
    if stat.S_ISREG(info.st_mode):
        identity.update(size=info.st_size, mtime_ns=info.st_mtime_ns)
    elif stat.S_ISDIR(info.st_mode):
        identity.update(mtime_ns=info.st_mtime_ns)
    else:
        raise ValidationError("Only regular files and folders can be renamed.")
    return identity


def source_root(
    source: Path,
    roots: Sequence[LibraryRoot],
    folder: bool,
    root_id: int | None = None,
) -> LibraryRoot:
    """A nested library, even a disabled one, is a separate ownership boundary."""
    root = max(
        (r for r in roots if source.is_relative_to(r.path)),
        key=lambda r: len(Path(r.path).parts),
        default=None,
    )
    if not root or not root.enabled or not root.allow_managed_writes:
        raise ValidationError("This library is disabled or does not allow managed writes.")
    if root_id is not None and root.id != root_id:
        raise ValidationError("This path is registered in a different library. Run Database Check.")
    if any(Path(r.path).is_relative_to(source) for r in roots):
        raise ValidationError("Library roots and their parent folders cannot be renamed.")
    if source.resolve() != source or source.is_symlink():
        raise ValidationError("Symbolic links cannot be renamed.")
    if not (source.is_dir() if folder else source.is_file()):
        raise ValidationError(
            "The folder is missing. Run Database Check before renaming."
            if folder
            else "The file is missing. Run Database Check before renaming."
        )
    return root


def check_target(
    source: Path,
    target: Path,
    root: LibraryRoot,
    roots: Sequence[LibraryRoot],
) -> None:
    base = Path(root.path)
    if (
        not target.is_relative_to(base)
        or target == base
        or ".." in target.parts
        or any(
            r.id != root.id
            and Path(r.path).is_relative_to(base)
            and (target.is_relative_to(r.path) or Path(r.path).is_relative_to(target))
            for r in roots
        )
    ):
        raise ValidationError("The new path must stay in the same library.")
    if target != source and target.is_relative_to(source):
        raise ValidationError("A folder cannot move inside itself.")
    if (
        any(len(os.fsencode(part)) > 255 for part in target.relative_to(base).parts)
        or len(str(target)) > 1000
    ):
        raise ValidationError("The proposed path is too long. Shorten the naming template.")
    if target.is_symlink() or target.resolve() != target:
        raise ValidationError("The proposed path contains a symbolic link.")
    for parent in target.parents:
        if parent == base:
            break
        if parent.exists() and not parent.is_dir():
            raise ValidationError("A file is in the way of the proposed folder path.")


def occupied(source: Path, target: Path) -> bool:
    if source == target:
        return False
    if target.is_symlink():
        return True
    if not target.exists():
        return False
    return not (
        source.parent == target.parent
        and path_key(source) == path_key(target)
        and source.samefile(target)
        and target.name not in os.listdir(target.parent)
    )


async def validate_move(
    session: AsyncSession,
    source: Path,
    target: Path,
    *,
    folder: bool,
) -> None:
    roots = list(await session.scalars(select(LibraryRoot)))
    root = source_root(source, roots, folder)
    check_target(source, target, root, roots)
    if not folder and (
        source.parent != target.parent or source.suffix.lower() != target.suffix.lower()
    ):
        raise ValidationError("File rename must keep the same folder and extension.")
    if source == target or occupied(source, target):
        raise ValidationError("A file or folder with that name already exists.")
