"""File selection shared by Mass Convert previews and queue discovery."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from sqlalchemy import select

from pullbox.core.archive_format import cbz_output_path
from pullbox.core.exceptions import ValidationError
from pullbox.core.filesystem_scan import iter_supported_files
from pullbox.core.library_root_resolution import resolve_path_inside_roots
from pullbox.models.library import FileFormat, LibraryFile, LibraryFileStorageMode, LibraryRoot
from pullbox.services.library_conversion_files import require_writable_conversion_source

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


_FORMATS = (FileFormat.CBR, FileFormat.CB7, FileFormat.PDF, FileFormat.CBZ)
_EXTENSIONS = frozenset(f".{fmt.value}" for fmt in _FORMATS)


class _Registration(NamedTuple):
    file_id: int
    issue_id: int | None
    mode: LibraryFileStorageMode
    root: str


@dataclass(frozen=True)
class MassConvertPlan:
    files: dict[Path, int]
    excluded_cbz_count: int
    blocked_count: int
    preview_key: str


def _scan(scope: str, selected: list[Path]) -> list[Path]:
    if scope != "folder":
        return list(dict.fromkeys(selected))
    return list(
        dict.fromkeys(p for root in selected for p in iter_supported_files(root, _EXTENSIONS))
    )


def _plan(
    paths: list[Path],
    registrations: dict[Path, _Registration],
    roots: set[Path],
    trash: Path,
    *,
    repack_cbz: bool,
    embed_metadata: bool,
) -> MassConvertPlan:
    eligible: dict[Path, os.stat_result] = {}
    excluded = blocked = 0
    for path in paths:
        if path.suffix.lower() not in _EXTENSIONS or path.is_relative_to(trash):
            continue
        record = registrations.get(path)
        if record and record.mode is not LibraryFileStorageMode.MANAGED:
            continue
        if not path.is_file():
            continue
        if path.suffix.lower() == ".cbz" and not repack_cbz:
            excluded += 1
            continue
        target = cbz_output_path(path)
        if (
            (record and (Path(record.root) not in roots or not path.is_relative_to(record.root)))
            or (embed_metadata and (not record or record.issue_id is None))
            or (target != path and os.path.lexists(target))
        ):
            blocked += 1
            continue
        try:
            if path.resolve() != path:
                blocked += 1
                continue
            require_writable_conversion_source(path)
            eligible[path] = path.stat()
        except (ValidationError, OSError):
            blocked += 1

    targets = Counter(cbz_output_path(p) for p in eligible)
    # Retain existing paired and conversion-only previews. A ComicInfo-only
    # preview must be renewed before it can authorize writing both documents.
    paired = embed_metadata
    digest = hashlib.sha256(json.dumps([str(trash), repack_cbz, paired, embed_metadata]).encode())
    files = {}
    for path, info in eligible.items():
        if targets[cbz_output_path(path)] > 1:
            blocked += 1
            continue
        files[path] = info.st_size
        digest.update(
            json.dumps(
                [
                    str(path),
                    registrations.get(path),
                    info.st_dev,
                    info.st_ino,
                    info.st_size,
                    info.st_mtime_ns,
                    info.st_ctime_ns,
                ]
            ).encode()
        )
    return MassConvertPlan(files, excluded, blocked, digest.hexdigest())


async def plan_mass_convert(
    session: AsyncSession,
    scope: str,
    selections: list[str],
    trash: Path,
    *,
    repack_cbz: bool,
    embed_metadata: bool,
) -> MassConvertPlan:
    root_rows = await session.execute(
        select(LibraryRoot.path).where(
            LibraryRoot.enabled.is_(True), LibraryRoot.allow_managed_writes.is_(True)
        )
    )
    roots = {Path(row[0]).resolve() for row in root_rows.all()}
    query = select(
        LibraryFile.file_path,
        LibraryFile.id,
        LibraryFile.issue_id,
        LibraryFile.storage_mode,
        LibraryRoot.path,
    ).join(LibraryRoot, LibraryRoot.id == LibraryFile.library_root_id)
    if scope == "library":
        result = await session.execute(
            query.where(LibraryFile.file_format.in_(_FORMATS)).order_by(LibraryFile.file_path)
        )
        registered = list(result.all())
        paths = [Path(row[0]) for row in registered]
    else:
        if not roots:
            raise ValidationError("No enabled library roots are available for conversion.")
        try:
            selected = [
                resolve_path_inside_roots(p, roots, require_dir=scope == "folder")
                for p in selections
            ]
        except ValueError as exc:
            raise ValidationError(str(exc)) from None
        paths = await asyncio.to_thread(_scan, scope, selected)
        registered = []
        for i in range(0, len(paths), 400):
            result = await session.execute(
                query.where(LibraryFile.file_path.in_([str(p) for p in paths[i : i + 400]]))
            )
            registered.extend(result.all())
    return await asyncio.to_thread(
        _plan,
        paths,
        {Path(p): _Registration(fid, iid, mode, root) for p, fid, iid, mode, root in registered},
        roots,
        trash.expanduser().resolve(),
        repack_cbz=repack_cbz,
        embed_metadata=embed_metadata,
    )
