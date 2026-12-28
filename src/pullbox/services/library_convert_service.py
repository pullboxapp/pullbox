"""Library browser helpers for immediate single-file conversions."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import structlog
from sqlalchemy import select

from pullbox.config import get_settings
from pullbox.core.archive import inspect_archive_page_count
from pullbox.core.archive_format import cbz_output_path
from pullbox.core.exceptions import JobCancelledError, ValidationError
from pullbox.core.file_safety import (
    get_archive_size_limit_bytes,
    is_dangerous_file_blocking_enabled,
)
from pullbox.models.library import FileFormat, LibraryFile, LibraryFileStorageMode
from pullbox.services.archive_metadata_binding import (
    ArchiveMetadataBindingError,
    read_archive_metadata_binding,
    require_unowned_metadata_file,
)
from pullbox.services.archive_metadata_publication import _fingerprint
from pullbox.services.file_variants import follow_verified_conversion, placement
from pullbox.services.library_conversion_files import (
    ConversionFile,
    ConversionSelection,
    prepare_conversion,
)
from pullbox.services.library_conversion_recovery import (
    publish_conversion,
    read_conversion_binding,
    record_conversion,
    recover_conversion,
)
from pullbox.services.library_mutation_coordination import (
    finish_short_mutation,
    lock_file_mutation_admission,
    require_no_archive_publication,
)
from pullbox.utilities.executors.archive_metadata_staging import ArchiveMetadataStagingError
from pullbox.utilities.settings import build_trash_destination

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.metadata_pdf_source import PdfQuality
    from pullbox.services.issue_file_metadata import PreparedFileMetadata
    from pullbox.utilities.executors.archive_subprocess import ControlCheck, ProgressCallback

logger = structlog.get_logger(__name__)


@dataclass(slots=True)
class LibraryConvertOutcome:
    """Immediate convert outcome returned to the API layer."""

    kind: str
    source_path: str
    target_path: str
    original_trash_path: str


async def _sync_converted_file_record(
    session: AsyncSession,
    *,
    before_path: str,
    after_path: str,
    metadata_embedded: bool = False,
    restore_has_comicinfo: bool | None = None,
    expected_file_id: int | None = None,
    verified_output: ConversionFile | None = None,
    restored_page_count: int | None = None,
) -> int | None:
    query = select(LibraryFile).where(
        LibraryFile.file_path == before_path,
        LibraryFile.storage_mode == LibraryFileStorageMode.MANAGED,
    )
    if expected_file_id is not None:
        query = query.where(LibraryFile.id == expected_file_id)
    result = await session.execute(query)
    library_file = result.scalar_one_or_none()
    if library_file is None:
        return None

    updated_path = Path(after_path)
    updated_format = FileFormat(updated_path.suffix.lstrip(".").casefold())
    previous = placement(library_file)
    previous_digest = library_file.file_hash
    pages = restored_page_count
    if pages is None:
        pages = await asyncio.to_thread(inspect_archive_page_count, updated_path)
    if (
        not verified_output
        or verified_output.path != updated_path
        or _fingerprint(updated_path) != verified_output.fingerprint
    ):
        raise ValidationError("The converted output changed. Review the file before retrying.")
    if before_path == after_path and updated_format == FileFormat.CBZ:
        from pullbox.services.metadata_sync_exemption import follow_repack

        await follow_repack(session, library_file, verified_output.digest)
    library_file.file_path = after_path
    library_file.file_name = updated_path.name
    library_file.file_format = updated_format
    library_file.file_hash = verified_output.digest
    library_file.page_count = pages
    if restore_has_comicinfo is not None:
        library_file.has_comicinfo = restore_has_comicinfo
    elif metadata_embedded:
        library_file.has_comicinfo = True
    if updated_path.exists():
        stat = updated_path.stat()
        library_file.file_size = stat.st_size
        library_file.file_modified_at = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
    await follow_verified_conversion(session, library_file, previous)
    from pullbox.services.story_arc_sync_queue import register_arc_file_changes

    await register_arc_file_changes(session, [(library_file, before_path, previous_digest)])
    return library_file.id


def _conversion_error_message(exc: Exception) -> str:
    if isinstance(exc, ArchiveMetadataBindingError):
        if exc.code == "import_operation_active":
            return (
                "An unfinished import or rollback still controls this file. "
                "Finish or cancel that operation, then retry conversion."
            )
        return (
            "This comic's metadata match needs review before conversion. "
            "Review the issue match, then retry."
        )
    if isinstance(exc, ArchiveMetadataStagingError):
        if str(exc) == "metadata_conflict":
            return (
                "The comic's embedded metadata disagrees with its library metadata. "
                "Review the file metadata before converting."
            )
        if exc.code in {"unsafe_archive", "archive_decompressed_size"}:
            return (
                "The source could not pass archive safety checks. "
                "Replace or repair it before converting."
            )
    if isinstance(exc, FileNotFoundError):
        return "Selected library item no longer exists on disk."
    if isinstance(exc, FileExistsError):
        return "A CBZ file with that name already exists."
    if isinstance(exc, ValueError):
        return str(exc)
    return "Conversion could not be completed."


async def convert_library_file(
    session: AsyncSession,
    *,
    source: Path,
    trash_dir: Path,
    trash_relative_path: str | Path,
    operation_id: UUID | None = None,
    require_paired_metadata: bool = False,
    repack_cbz: bool = False,
    reviewed_metadata: PreparedFileMetadata | None = None,
    file_sync: bool = False,
    selection: ConversionSelection | None = None,
    pdf_quality: PdfQuality = "medium",
    acquisition: bool = False,
    check_control: ControlCheck | None = None,
    progress: ProgressCallback | None = None,
) -> LibraryConvertOutcome:
    """Own the conversion session lifecycle, retaining recoverable public artifacts."""
    if session.new or session.dirty or session.deleted or session.in_nested_transaction():
        raise ValidationError("Conversion requires a clean session.")
    if file_sync and (not require_paired_metadata or reviewed_metadata is None or acquisition):
        raise ValidationError("File synchronization requires an existing-file metadata plan.")
    source = source.absolute()
    operation_id = operation_id or uuid4()
    target = cbz_output_path(source)
    relative = Path(trash_relative_path)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValidationError("Invalid conversion trash location.")
    backup = build_trash_destination(trash_dir.absolute(), source, relative_path=relative)
    backup = backup.parent / f"conversion-{operation_id.hex}" / backup.name
    try:
        await lock_file_mutation_admission(session)
        await require_no_archive_publication(
            session, source, target, backup, include_descendants=False
        )
        binding = await read_conversion_binding(session, source)
        if selection is not None:
            selection.check(source, binding)
        metadata_state = None
        limit = None
        policy_limit = None
        block_dangerous = True
        if (
            (
                require_paired_metadata
                or reviewed_metadata is not None
                or (selection is None and get_settings().metadata_paired_conversion_writer_enabled)
            )
            and binding.file_id is not None
            and binding.issue_id is not None
        ):
            await require_unowned_metadata_file(session, binding.file_id)
            captured = await read_archive_metadata_binding(
                session,
                binding.file_id,
                expected_issue_id=binding.issue_id,
                allow_conversion_source=True,
            )
            metadata_state = captured.metadata
            if reviewed_metadata is not None:
                if (
                    not reviewed_metadata.preview.ready
                    or not (
                        reviewed_metadata.preview.converts_to_cbz
                        or (file_sync and repack_cbz and source == target)
                    )
                    or reviewed_metadata.target.path != source
                    or reviewed_metadata.target.binding != captured
                ):
                    raise ArchiveMetadataBindingError("approval_changed")
                await asyncio.to_thread(reviewed_metadata.target.check_unchanged)
            limit = await get_archive_size_limit_bytes(session)
            policy_limit = limit
            if (
                not file_sync
                and reviewed_metadata is not None
                and reviewed_metadata.approved_resource_limit is not None
            ):
                limit = max(limit, reviewed_metadata.approved_resource_limit)
            block_dangerous = await is_dangerous_file_blocking_enabled(session)
        if require_paired_metadata and metadata_state is None:
            raise ValidationError("Paired conversion requires a verified library issue match.")
        same_path_repack = (
            repack_cbz
            and (metadata_state is not None or selection is not None)
            and target == source
        )
        if not same_path_repack and (target.exists() or target.is_symlink() or target == source):
            raise FileExistsError
        owner = (
            await session.get(LibraryFile, reviewed_metadata.preview.file_id)
            if same_path_repack and file_sync and reviewed_metadata
            else None
        )
        await session.commit()
        from pullbox.services.acquisition_projection import InitialProjection

        projection = None
        used_sync_exemption = False
        if owner is not None and reviewed_metadata and policy_limit:
            from pullbox.services.metadata_sync_exemption import checked_sync_limit

            budget = await checked_sync_limit(
                owner, reviewed_metadata.target, reviewed_metadata.preview.review_key, policy_limit
            )
            if budget:
                limit = budget
                used_sync_exemption = True
        if reviewed_metadata and (
            reviewed_metadata.genre_projection or reviewed_metadata.arc_projection
        ):
            projection = InitialProjection(
                genre_projection=reviewed_metadata.genre_projection,
                arc_projection=reviewed_metadata.arc_projection,
            )
        async with prepare_conversion(
            source,
            backup,
            binding,
            metadata_state=metadata_state,
            max_uncompressed_bytes=limit,
            metadata_policy_limit=policy_limit,
            block_dangerous=block_dangerous,
            reviewed=(reviewed_metadata.series, reviewed_metadata.issue)
            if reviewed_metadata
            else None,
            primary_identity=reviewed_metadata.primary if reviewed_metadata else None,
            shared_choices=reviewed_metadata.shared_choices if reviewed_metadata else None,
            projection=projection,
            issue_only=acquisition,
            file_sync=reviewed_metadata if file_sync else None,
            used_sync_exemption=used_sync_exemption,
            verified_collection=bool(
                reviewed_metadata and reviewed_metadata.target.binding.verified_collection
            ),
            corrections=reviewed_metadata.comicinfo_corrections
            if reviewed_metadata
            else frozenset(),
            expected_source=selection.fingerprint
            if selection
            else (reviewed_metadata.target.fingerprint if reviewed_metadata else None),
            file_converter=selection is not None,
            pdf_quality=pdf_quality,
            check_control=check_control,
            progress=progress,
        ) as plan:
            if check_control is not None:
                await check_control()
            await record_conversion(session, plan, operation_id)
            await finish_short_mutation(asyncio.create_task(session.commit()))
            if check_control is not None:
                await check_control()
            await publish_conversion(session, operation_id)
            await finish_short_mutation(asyncio.create_task(session.commit()))
            state = await recover_conversion(session, operation_id)
            if state != "complete":
                raise ValidationError(
                    "Conversion needs review. The original and recovery evidence were preserved."
                )
        return LibraryConvertOutcome("file", str(source), str(target), str(backup))
    except BaseException as exc:
        await session.rollback()
        if isinstance(exc, (ValidationError, JobCancelledError)) or not isinstance(exc, Exception):
            raise
        logger.warning(
            "library_conversion_interrupted", operation_id=str(operation_id), exc_info=True
        )
        raise ValidationError(_conversion_error_message(exc)) from exc
