"""Bind an API scan to an operator-approved directory and exact source identities."""

import asyncio
import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.config import get_settings
from pullbox.core.collection_scan_grouping import _is_scan_candidate_file
from pullbox.core.collection_scanner import COMIC_EXTENSIONS, IGNORE_DIRS
from pullbox.core.exceptions import ConfigurationError, ValidationError
from pullbox.core.file_safety import get_allowed_extensions
from pullbox.core.library_file_ownership import (
    build_file_identity_signature,
    resolve_referenced_source_root,
)
from pullbox.models.import_job import (
    ImportedFile,
    ImportFileHandlingMode,
    ImportJob,
    ImportSourceType,
)
from pullbox.models.library import LibraryRoot

ALIAS = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
MAX_FILES = 200
STAMP = "api_v2_scan"


def changed() -> ValidationError:
    return ValidationError(
        "The reviewed scan is unavailable or changed. Review the selection again."
    )


def aliases() -> dict[str, Path]:
    result = {}
    for name, value in get_settings().api_import_sources.items():
        root = Path(value)
        if (
            re.fullmatch(ALIAS, name)
            and root.is_absolute()
            and root != root.parent
            and ".." not in root.parts
            and not re.search(r"[\x00-\x1f\x7f]", value)
        ):
            result[name] = root
    return result


def valid_name(value: str) -> bool:
    return (
        0 < len(value) <= 1000
        and not re.search(r"[:\\\x00-\x1f\x7f]", value)
        and all(
            part and not part.startswith(".") and part not in IGNORE_DIRS
            for part in value.split("/")
        )
    )


@dataclass(frozen=True)
class Selection:
    root: Path
    paths: list[str]
    sizes: list[int]
    digest: str


def _inspect(
    alias: str,
    files: list[str],
    extensions: frozenset[str],
    root_id: int,
    root_path: str,
    handling: ImportFileHandlingMode,
    reference_paths: list[str],
) -> Selection:
    configured = aliases().get(alias)
    if configured is None or not 1 <= len(files) <= MAX_FILES:
        raise changed()
    root = configured.resolve(strict=True)
    library = Path(root_path).resolve(strict=True)
    if root == root.parent or not root.is_dir() or not library.is_dir():
        raise changed()
    boundaries = [Path(p).resolve(strict=False) for p in reference_paths]
    root_stat, library_stat = root.stat(), library.stat()
    proof = hashlib.sha256()
    proof.update(
        json.dumps(
            [
                alias,
                str(root),
                root_stat.st_dev,
                root_stat.st_ino,
                handling.value,
                root_id,
                str(library),
                library_stat.st_dev,
                library_stat.st_ino,
            ]
        ).encode()
    )
    sizes = []
    paths = []
    identities = set()
    for name in files:
        if not valid_name(name):
            raise changed()
        path = root / name
        if not _is_scan_candidate_file(path, extensions) or len(str(path)) > 1000:
            raise changed()
        # No symlink components, including links back into the same source.
        if path.resolve(strict=True) != path or not os.access(path, os.R_OK):
            raise changed()
        if handling == ImportFileHandlingMode.IN_PLACE and (
            not path.is_relative_to(library) or sum(path.is_relative_to(p) for p in boundaries) != 1
        ):
            raise changed()
        signature = build_file_identity_signature(path)
        identity = (signature["device"], signature["inode"])
        if signature["resolved_path"] != str(path) or identity in identities:
            raise changed()
        identities.add(identity)
        proof.update(json.dumps(signature, sort_keys=True).encode())
        paths.append(str(path))
        sizes.append(int(signature["size"]))
    return Selection(root, paths, sizes, proof.hexdigest())


async def inspect_selection(
    session: AsyncSession,
    alias: str,
    files: list[str],
    handling: ImportFileHandlingMode,
    target: int | None,
    *,
    lock: bool = False,
) -> Selection:
    source = aliases().get(alias)
    if source is None:
        raise changed()
    roots = select(LibraryRoot).where(LibraryRoot.enabled.is_(True)).order_by(LibraryRoot.id)
    if handling == ImportFileHandlingMode.MANAGED_COPY:
        if target is None:
            raise changed()
        roots = roots.where(LibraryRoot.id == target, LibraryRoot.allow_managed_writes.is_(True))
    else:
        if target is not None:
            raise changed()
        roots = roots.where(LibraryRoot.allow_referenced_registrations.is_(True))
    available = list(await session.scalars(roots.with_for_update() if lock else roots))
    if not available:
        raise changed()
    reference_paths = []
    if handling == ImportFileHandlingMode.IN_PLACE:
        library, _ = await resolve_referenced_source_root(session, source, None)
        reference_paths = [r.path for r in available]
    else:
        library = available[0]
    extensions = COMIC_EXTENSIONS.intersection(await get_allowed_extensions(session))
    return await asyncio.to_thread(
        _inspect, alias, files, extensions, library.id, library.path, handling, reference_paths
    )


async def verify_scan_selection(
    session: AsyncSession, job: ImportJob, *, staged: bool = False, lock: bool = False
) -> None:
    """Recheck the approved source and, after inventory, the files used for matching."""
    policy = getattr(job, "ingest_policy_snapshot", None) or {}
    if STAMP not in policy:
        return
    stamp = policy[STAMP]
    if (
        not isinstance(stamp, dict)
        or not isinstance(stamp.get("source"), str)
        or job.source_type != ImportSourceType.FILESYSTEM
        or not job.selected_file_paths
        or job.file_formats
        or job.monitored
        or job.search_on_add
        or job.future_layout_requested
        or job.story_arc_import_requested
        or job.story_arc_materialization_requested
    ):
        raise changed()
    try:
        root = Path(job.source_path)
        files = [Path(p).relative_to(root).as_posix() for p in job.selected_file_paths]
        current = await inspect_selection(
            session,
            stamp["source"],
            files,
            job.file_handling_mode,
            job.target_library_root_id,
            lock=lock,
        )
    except (ConfigurationError, OSError, RuntimeError, ValueError, TypeError) as exc:
        raise changed() from exc
    if (
        current.root != root
        or current.paths != job.selected_file_paths
        or current.digest != stamp.get("digest")
    ):
        raise changed()
    if staged:
        query = (
            select(ImportedFile.file_path)
            .where(ImportedFile.import_job_id == job.id)
            .order_by(ImportedFile.id)
            .limit(MAX_FILES + 1)
        )
        paths = await session.scalars(query.with_for_update() if lock else query)
        if sorted(paths) != sorted(current.paths):
            raise changed()
