"""Read-only selection and archive checks for one-off conversion jobs."""

from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from pullbox.core.archive import ArchiveError, ArchiveReader
from pullbox.core.archive_format import cbz_output_path
from pullbox.core.exceptions import ValidationError
from pullbox.core.file_safety import (
    DANGEROUS_EXTENSIONS,
    get_archive_size_limit_bytes,
    has_archive_member_path_traversal,
    is_dangerous_file_blocking_enabled,
)
from pullbox.models import LibraryFile, LibraryRoot
from pullbox.services.archive_metadata_binding import (
    ArchiveMetadataBindingError,
    read_archive_metadata_binding,
)
from pullbox.services.archive_metadata_publication import (
    ArchivePublicationError,
    _file_work,
    _fingerprint,
)
from pullbox.services.library_conversion_files import (
    ConversionSelection,
    require_writable_conversion_source,
    verify_conversion_source,
)
from pullbox.services.metadata_sync_exemption import KEY, approval_matches
from pullbox.utilities.executors.conversion_checksums import conversion_claims
from pullbox.utilities.schemas import (
    ConvertBlockedFile,
    ConvertPreviewFileInfo,
    ConvertPreviewResponse,
)

if TYPE_CHECKING:
    from threading import Event

    from sqlalchemy.ext.asyncio import AsyncSession

FORMATS = frozenset({"cb7", "cbr", "cbz", "pdf"})
MISSING = "No verified checksum. Review this copy in Reconcile metadata before converting."


@dataclass(frozen=True)
class FileConvertPlan:
    preview: ConvertPreviewResponse
    items: list[dict[str, Any]]
    claims: dict[str, dict[str, Any]]


def _inspect_archive(path: Path, limit: int | None, dangerous: bool) -> None:
    reader = ArchiveReader(path)
    if reader.format != path.suffix.lower()[1:]:
        raise ValidationError("The archive contents do not match the selected format.")
    if reader.format == "pdf":
        return
    seen = set()
    total = 0
    for member in reader.list_members():
        if member.is_link or has_archive_member_path_traversal(member.name):
            raise ValidationError("The archive contains a linked or unsafe entry.")
        if not member.is_regular_file:
            continue
        name = str(PurePosixPath(member.name.replace("\\", "/"))).casefold()
        if name in seen:
            raise ValidationError("The archive has duplicate entry names. Review the original.")
        seen.add(name)
        if dangerous and Path(name).suffix in DANGEROUS_EXTENSIONS:
            raise ValidationError("The archive contains a blocked file type.")
        total += member.size
        if limit is not None and total > limit:
            raise ValidationError("The expanded archive exceeds the configured size limit.")
    if not seen:
        raise ValidationError("The archive contains no files.")


async def plan_file_convert(
    session: AsyncSession, config: dict[str, Any], *, verify_checksum: bool = True
) -> FileConvertPlan:
    """Bind the displayed selection to the exact registrations, paths and file versions."""
    paths = list(dict.fromkeys(Path(p) for p in config.get("file_paths", [])))
    fmt = config.get("source_format") or (paths[0].suffix.lower()[1:] if paths else "cbr")
    sync = config.get("sync_metadata") is True
    roots = {
        Path(r.path).resolve(): (r.id, r.enabled and r.allow_managed_writes)
        for r in (await session.scalars(select(LibraryRoot))).all()
    }
    trash = Path(config["trash_folder"]).resolve() if config.get("trash_folder") else None
    targets = Counter(cbz_output_path(p) for p in paths)
    claims = await conversion_claims(session, list(map(str, paths)))
    occupied: set[str] = set()
    outputs = [str(p) for p in targets]
    for start in range(0, len(outputs), 400):
        occupied.update(
            await session.scalars(
                select(LibraryFile.file_path).where(
                    LibraryFile.file_path.in_(outputs[start : start + 400])
                )
            )
        )
    limit = await get_archive_size_limit_bytes(session)
    dangerous = await is_dangerous_file_blocking_enabled(session)
    approved: set[str] = set()
    if sync and fmt == "cbz":
        # Only a paired repack can consume this approval. The writer checks it again
        # against the measured size, exact digest and current policy before publication.
        for start in range(0, len(outputs), 400):
            registered = await session.scalars(
                select(LibraryFile).where(LibraryFile.file_path.in_(outputs[start : start + 400]))
            )
            for file in registered:
                if not (file.naming_snapshot or {}).get(KEY):
                    continue
                try:
                    binding = await read_archive_metadata_binding(session, file.id)
                except ArchiveMetadataBindingError:
                    continue
                if approval_matches(file, binding, file.file_hash, limit):
                    approved.add(file.file_path)

    def inspect(path: Path, stop: Event) -> ConversionSelection:
        root = next((parent for parent in path.parents if parent in roots), None)
        if root is None or not roots[root][1] or ".." in path.parts:
            raise ValidationError("Select a file in an enabled library root that allows writes.")
        if (trash and path.is_relative_to(trash)) or ".trash" in path.parts:
            raise ValidationError("Files in Trash cannot be converted.")
        if fmt not in FORMATS or path.suffix.lower() != f".{fmt}":
            raise ValidationError("Select a file matching the source format.")
        if path.resolve() != path or not path.is_file():
            raise ValidationError("The selected file is missing or linked.")
        require_writable_conversion_source(path)
        claim = claims.get(str(path), {})
        if claim:
            if claim["storage"] != "managed" or claim["root_id"] != roots[root][0]:
                raise ValidationError(
                    "Referenced files or files with a different owner cannot be converted."
                )
            if not claim["digest"]:
                raise ValidationError(MISSING)
        if sync and not claim.get("issue_id"):
            raise ValidationError("Link a managed issue or turn off Synchronize metadata.")
        target = cbz_output_path(path)
        if targets[target] > 1 or (
            target != path and (os.path.lexists(target) or str(target) in occupied)
        ):
            raise ValidationError(
                "The output path is already occupied or assigned to another file."
            )
        before = _fingerprint(path)
        if not before:
            raise ValidationError("The file is no longer available.")
        _inspect_archive(path, None if str(path) in approved else limit, dangerous)
        if verify_checksum and claim:
            try:
                verify_conversion_source(path, claim["digest"], stop)
            except ArchivePublicationError as exc:
                raise ValidationError("The file changed. Refresh the preview.") from exc
        if _fingerprint(path) != before:
            raise ValidationError("The file changed. Refresh the preview.")
        return ConversionSelection(
            fingerprint=before,
            root_id=roots[root][0],
            file_id=claim.get("file_id"),
            issue_id=claim.get("issue_id"),
            expected_digest=claim.get("digest"),
        )

    def build(stop: Event) -> FileConvertPlan:
        items = []
        files = []
        blocked = []
        parent = (
            Path(os.path.commonpath([p.parent for p in paths]))
            if paths and all(p.is_absolute() for p in paths)
            else None
        )
        for path in paths:
            if stop.is_set():
                break
            item: dict[str, Any] = {
                "operation": "convert",
                "file_path": str(path),
                "conversion_claim": claims.get(str(path)),
                "trash_relative_path": str(path.relative_to(parent)) if parent else path.name,
            }
            items.append(item)
            try:
                selected = inspect(path, stop)
            except (ValidationError, OSError, ArchiveError, RuntimeError) as exc:
                reason = (
                    str(exc)
                    if isinstance(exc, ValidationError)
                    else "The archive could not be read safely."
                )
                item["blocked"] = reason
                blocked.append(
                    ConvertBlockedFile(
                        path=str(path), reason=reason, missing_checksum=reason == MISSING
                    )
                )
                continue
            item["selection"] = selected.model_dump(mode="json")
            files.append(
                ConvertPreviewFileInfo(
                    path=str(path),
                    output_path=str(cbz_output_path(path)),
                    size_bytes=selected.fingerprint[2],
                )
            )
        key = hashlib.sha256(
            json.dumps(
                [fmt, sync, config.get("pdf_quality", "medium"), str(trash), items], sort_keys=True
            ).encode()
        ).hexdigest()
        preview = ConvertPreviewResponse(
            source_format=fmt,
            target_format="cbz",
            total_count=len(files),
            lossless=fmt != "pdf",
            total_size_bytes=sum(f.size_bytes for f in files),
            files=files[:100],
            blocked=blocked,
            preview_key=key if files and not blocked else None,
        )
        return FileConvertPlan(preview, items, claims)

    return await _file_work(build)
