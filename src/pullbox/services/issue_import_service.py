"""Shared validation and execution helpers for manual issue file imports."""

from __future__ import annotations

import asyncio
import inspect
import os
import sys
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zipfile import BadZipFile

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import joinedload

from pullbox.config import get_settings
from pullbox.core.exceptions import NotFoundError
from pullbox.core.file_ops import register_library_file
from pullbox.core.file_safety import (
    FileSafetyError,
    classify_resource_safety_exception,
    get_allowed_extensions,
    get_archive_size_limit_bytes,
    is_dangerous_file_blocking_enabled,
    run_safety_checks,
)
from pullbox.core.library_file_ownership import build_file_identity_signature
from pullbox.core.library_policy import (
    LibraryIngestPolicy,
    load_effective_library_ingest_policy,
    load_library_ingest_policy,
)
from pullbox.core.library_root_resolution import preferred_managed_root_id
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile, MatchConfidence
from pullbox.models.series import Series
from pullbox.schemas.issue import ManualMetadataApproval
from pullbox.services.archive_metadata_binding import ArchiveMetadataBindingError
from pullbox.services.archive_metadata_writing import validate_metadata_archive_members
from pullbox.services.issue_file_service import resolve_configured_utility_trash_dir
from pullbox.services.managed_comicinfo_review import ManagedComicInfoReview
from pullbox.services.manual_import_identity import (
    ManualIssueImportError as ManualIssueImportError,
)
from pullbox.services.manual_import_identity import (
    check_manual_import_identity,
    require_same_manual_source,
)
from pullbox.services.manual_import_metadata_review import (
    preview_manual_import_metadata,
    preview_manual_source_metadata,
)
from pullbox.services.manual_paired_metadata import (
    materialize_manual_metadata,
    read_manual_metadata_plan,
)
from pullbox.utilities.comicinfo import (
    ComicInfoOutput,
    PreserveOriginalComicArchiveError,
    materialize_cbz_with_comicinfo,
)
from pullbox.utilities.executors.archive_metadata_staging import ArchiveMetadataStagingError
from pullbox.utilities.executors.archive_subprocess import ControlCheck, convert_file_interruptible
from pullbox.utilities.executors.file_converter import convert_file

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator
    from zipfile import ZipFile

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.schemas.issue_file_metadata import FileMetadataApproval
    from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
    from pullbox.services.acquisition_projection import InitialProjection
    from pullbox.services.direct_pack_paired_metadata import StagedPackMember
    from pullbox.services.download_identity import VerifiedComic


@contextmanager
def _manual_archive_errors() -> Iterator[None]:
    try:
        yield
    except (BadZipFile, EOFError, zlib.error) as exc:
        raise ManualIssueImportError(
            status_code=400,
            detail="Pullbox could not read every archive member. "
            "Choose a complete copy and retry. The selected file was left unchanged.",
        ) from exc
    except FileSafetyError as exc:
        if classify_resource_safety_exception(exc):
            raise
        raise ManualIssueImportError(status_code=400, detail=exc.reason) from exc


class ManualMoveRequiresCopyError(ManualIssueImportError):
    def __init__(self) -> None:
        super().__init__(
            status_code=409,
            detail="Pullbox could not update ComicInfo.xml without risking a disagreement "
            "with MetronInfo.xml. The source was not moved. Choose Copy instead to keep "
            "the original and preserve both documents in the library copy.",
            headers={"X-Pullbox-Import-Recovery": "copy-instead"},
        )


class _ManualTransferReview(ManagedComicInfoReview):
    def render_before_move(
        self, archive: ZipFile, payload: dict[str, Any], path: Path
    ) -> ComicInfoOutput:
        try:
            return self.render(archive, payload, path)
        except PreserveOriginalComicArchiveError as exc:
            # Offer Copy only if every member of the inspected source can actually be read.
            if archive.testzip() is not None:
                raise BadZipFile("A comic archive member failed its checksum.") from exc
            raise ManualMoveRequiresCopyError from exc


async def _manual_transfer_review(
    session: AsyncSession, source: Path, allow_size_once: bool
) -> _ManualTransferReview:
    limit = sys.maxsize if allow_size_once else await get_archive_size_limit_bytes(session)
    block_dangerous = await is_dangerous_file_blocking_enabled(session)
    if source.suffix.lower() != ".cbz":
        # The converter may expand the source before the final ZIP directory is checked.
        with _manual_archive_errors():
            await asyncio.to_thread(
                run_safety_checks, source, block_dangerous=block_dangerous, max_archive_size=limit
            )
    return _ManualTransferReview(
        validate_members=partial(
            validate_metadata_archive_members,
            limit=limit,
            block_dangerous=block_dangerous,
        )
    )


def _check_move_source(source: Path) -> None:
    if hasattr(os, "statvfs") and os.statvfs(source).f_flag & os.ST_RDONLY:
        reason = "The source is on a read-only mount."
    elif not os.access(source.parent, os.W_OK | os.X_OK):
        reason = "Pullbox cannot remove files from the source folder."
    else:
        return
    raise ManualIssueImportError(
        status_code=409,
        detail=(
            f"{reason} Move needs permission to remove the original. "
            "In Settings > Media Management, set File Transfer Method to Copy and retry. "
            "No files were changed."
        ),
    )


@dataclass(slots=True)
class PreparedManualIssueImport:
    """Validated inputs for one manual issue import run."""

    issue: Issue
    issue_id: int
    source_path: Path
    ingest_policy: LibraryIngestPolicy


@dataclass(slots=True)
class ManualIssueImportResult:
    """Result payload for a completed manual issue import."""

    issue_id: int
    library_file: LibraryFile
    ingest_policy: LibraryIngestPolicy


async def prepare_manual_issue_import(
    session: AsyncSession,
    *,
    issue_id: int,
    file_path: str,
    move_to_library: bool | None,
) -> PreparedManualIssueImport:
    """Load and validate a manual issue-import request."""
    result = await session.execute(
        select(Issue)
        .options(
            joinedload(Issue.series).joinedload(Series.publisher),
            joinedload(Issue.library_file),
        )
        .where(Issue.id == issue_id)
        .execution_options(populate_existing=True)
    )
    issue = result.unique().scalar_one_or_none()
    if issue is None:
        raise NotFoundError("Issue", issue_id)

    if move_to_library is False:
        raise ManualIssueImportError(
            status_code=422,
            detail=(
                "Manual issue import now always creates a library artifact. "
                "The deprecated move_to_library=false override is no longer supported."
            ),
        )

    if "\x00" in file_path:
        raise ManualIssueImportError(
            status_code=400,
            detail="Invalid file path: contains null bytes",
        )

    # Manual imports intentionally accept operator-selected absolute files; the path is
    # resolved strictly and extension-validated before any library mutation happens.
    # codeql[py/path-injection]
    source_path = Path(file_path).expanduser()
    if not source_path.is_absolute():
        raise ManualIssueImportError(
            status_code=400,
            detail="File path must be absolute",
        )
    try:
        source_path = source_path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ManualIssueImportError(
            status_code=400,
            detail="File not found on disk",
        ) from None
    if not source_path.is_file():
        raise ManualIssueImportError(
            status_code=400,
            detail="Path is a directory, not a file",
        )

    allowed_extensions = await get_allowed_extensions(session)
    ext = source_path.suffix.lower()
    if ext not in allowed_extensions:
        supported = ", ".join(sorted(allowed_extensions))
        raise ManualIssueImportError(
            status_code=400,
            detail=f"Unsupported format '{ext}'. Supported: {supported}",
        )

    root_id = getattr(getattr(issue, "series", None), "library_root_id", None)
    ingest_policy = (
        await load_effective_library_ingest_policy(session, root_id)
        if root_id is not None
        else await load_library_ingest_policy(session)
    )
    return PreparedManualIssueImport(
        issue=issue,
        issue_id=issue.id,
        source_path=source_path,
        ingest_policy=ingest_policy,
    )


async def execute_manual_issue_import(
    session: AsyncSession,
    prepared: PreparedManualIssueImport,
    *,
    use_paired_metadata: bool = True,
    operator_selected_file: bool = True,
    preserve_source: bool = False,
    reviewed_target: str | None = None,
    metadata_approval: FileMetadataApproval | None = None,
    restore_only: bool = False,
    recovery_editor: IssueMetadataEditorReview | None = None,
    staged_pack_member: StagedPackMember | None = None,
    client_pack_member: bool = False,
    download_proof: VerifiedComic | None = None,
    legacy_materializer: Callable[..., Awaitable[bool]] | None = None,
    allow_resource_safety_exception: bool = False,
    preparation_progress_callback: Callable[[str, int, int, str], Any] | None = None,
    transfer_progress_callback: Callable[[int, int], Any] | None = None,
    comicinfo_progress_callback: Callable[[str, int, int, str], Any] | None = None,
    cancellation_check: ControlCheck | None = None,
) -> ManualIssueImportResult:
    """Import one validated file into the library for the selected issue."""
    paired = staged_pack_member is not None or (
        use_paired_metadata
        and get_settings().metadata_paired_import_writer_enabled
        and prepared.ingest_policy.update_embedded_comicinfo_from_match
    )
    factory = (
        async_sessionmaker(session.bind, expire_on_commit=False)
        if paired and staged_pack_member is None
        else None
    )
    plan = None
    reviewed = None
    source_signature = None
    checked_source = (
        await check_manual_import_identity(session, prepared.issue, prepared.source_path)
        if operator_selected_file
        else None
    )
    if metadata_approval is not None and (not paired or staged_pack_member is not None):
        raise ManualIssueImportError(
            status_code=409, detail="Import settings changed; preview metadata again."
        )
    if (restore_only and metadata_approval is None) or (
        recovery_editor is not None and not restore_only
    ):
        raise ManualIssueImportError(
            status_code=409, detail="A current restoration preview is required."
        )
    manual_approval = (
        metadata_approval if isinstance(metadata_approval, ManualMetadataApproval) else None
    )
    editor = manual_approval.editor if manual_approval is not None else recovery_editor
    # A Follow-up reference must remain usable even if the normal policy is Move.
    copy_source = paired or preserve_source
    check_manual_transfer = (
        operator_selected_file
        and not paired
        and prepared.ingest_policy.update_embedded_comicinfo_from_match
        and (preserve_source or prepared.ingest_policy.post_processing_method in {"copy", "move"})
    )
    separate_copy = preserve_source or (
        check_manual_transfer and prepared.ingest_policy.post_processing_method == "copy"
    )
    if not copy_source and prepared.ingest_policy.post_processing_method == "move":
        await asyncio.to_thread(_check_move_source, prepared.source_path)
    if staged_pack_member is not None:
        prepared = await prepare_manual_issue_import(
            session,
            issue_id=prepared.issue_id,
            file_path=str(prepared.source_path),
            move_to_library=True,
        )
        if prepared.ingest_policy != staged_pack_member.plan.policy:
            raise ManualIssueImportError(
                status_code=409, detail="Import settings changed; retry with the current settings."
            )
    if factory is not None:
        if session.new or session.dirty or session.deleted:
            raise ManualIssueImportError(
                status_code=409, detail="Finish pending changes before importing paired metadata."
            )
        prepared = await prepare_manual_issue_import(
            session,
            issue_id=prepared.issue_id,
            file_path=str(prepared.source_path),
            move_to_library=True,
        )
        if not prepared.ingest_policy.update_embedded_comicinfo_from_match:
            raise ManualIssueImportError(
                status_code=409, detail="Import settings changed; retry with the current settings."
            )
        try:
            async with factory() as reader:
                plan = await read_manual_metadata_plan(reader, prepared.issue_id)
            if plan.policy != prepared.ingest_policy:
                raise ValueError("Import settings changed; retry with the current settings.")
            if plan.policy.post_processing_method not in {"copy", "move"}:
                raise ValueError("Paired metadata requires Copy or Move, not linked files.")
        except ArchiveMetadataBindingError as exc:
            from pullbox.services.issue_file_metadata import file_metadata_error

            raise ManualIssueImportError(status_code=409, detail=file_metadata_error(exc)) from None
        except ValueError as exc:
            raise ManualIssueImportError(
                status_code=409,
                detail="Import metadata needs review before retrying. " + str(exc),
            ) from None
        source_signature = await asyncio.to_thread(
            build_file_identity_signature, prepared.source_path
        )
        if metadata_approval is not None:
            try:
                prepare_review = (
                    preview_manual_source_metadata
                    if manual_approval is not None
                    else preview_manual_import_metadata
                )
                reviewed = await prepare_review(
                    plan, prepared.source_path, metadata_approval.choices, editor=editor
                )
                if (
                    not reviewed.preview.ready
                    or reviewed.preview.review_key != metadata_approval.review_key
                ):
                    raise ValueError("Approval changed")
            except ValueError:
                raise ManualIssueImportError(
                    status_code=409,
                    detail=(
                        "The file, metadata or choices changed. Preview and review metadata again."
                    ),
                ) from None

    async def converter_with_progress(
        source: Path,
        target_format: str,
        destination: Path | None = None,
        *,
        allow_resource_safety_exception: bool = False,
    ) -> Path:
        if staged_pack_member is not None:
            return staged_pack_member.staged.path
        if paired:

            async def conversion_progress(stage: str, current: int, total: int, unit: str) -> None:
                if preparation_progress_callback is not None:
                    reported = preparation_progress_callback(stage, current, total, unit)
                    if inspect.isawaitable(reported):
                        await reported

            return await convert_file_interruptible(
                source,
                target_format,
                destination,
                cancellation_check=cancellation_check,
                progress_callback=conversion_progress,
                allow_resource_safety_exception=allow_resource_safety_exception,
            )
        return await convert_file(
            source,
            target_format,
            destination,
            progress_callback=preparation_progress_callback,
            allow_resource_safety_exception=allow_resource_safety_exception,
        )

    converter = (
        converter_with_progress if paired or preparation_progress_callback is not None else None
    )

    projection = staged_pack_member.staged.projection if staged_pack_member else None
    digest = (
        str(staged_pack_member.output_signature["content_digest"])
        if projection and staged_pack_member
        else ""
    )

    def capture_projection(value: InitialProjection, sha256: str) -> None:
        nonlocal projection, digest
        projection, digest = value, sha256

    async def materialize_cbz_with_progress(
        source: Path,
        target: Path,
        comicinfo_payload: dict[str, Any],
        *,
        transfer_method: str,
        progress_callback: Callable[[str, int, int, str], Any] | None = None,
    ) -> bool:
        if staged_pack_member is not None:
            return await staged_pack_member.materialize(source, target)
        if factory is not None and plan is not None and source_signature is not None:

            async def paired_progress(stage: str, current: int, total: int, unit: str) -> None:
                if progress_callback is not None:
                    reported = progress_callback(stage, current, total, unit)
                    if inspect.isawaitable(reported):
                        await reported

            try:
                return await materialize_manual_metadata(
                    factory,
                    plan,
                    prepared.source_path,
                    source_signature,
                    source,
                    target,
                    allow_resource_safety_exception=allow_resource_safety_exception,
                    cancellation_check=cancellation_check,
                    progress_callback=paired_progress,
                    reviewed=reviewed,
                    on_projection=capture_projection,
                )
            except (ArchiveMetadataStagingError, ValueError) as exc:
                if isinstance(exc, ArchiveMetadataStagingError) and str(exc) != "metadata_conflict":
                    raise ManualIssueImportError(
                        status_code=400,
                        detail=(
                            "The source archive could not be prepared safely. "
                            "The source file has not been changed. Check or replace it, then retry."
                        ),
                    ) from None
                raise ManualIssueImportError(
                    status_code=409,
                    detail=(
                        "Import metadata needs review. The source file has not been changed. "
                        "Reconcile its embedded ComicInfo.xml / MetronInfo.xml with the selected "
                        "issue, or choose a corrected source file, then retry."
                    ),
                ) from None
        if manual_review is not None:
            with _manual_archive_errors():
                if transfer_method == "move":
                    return await asyncio.to_thread(
                        materialize_cbz_with_comicinfo,
                        source,
                        target,
                        comicinfo_payload,
                        transfer_method="move",
                        progress_callback=progress_callback,
                        pair_renderer=manual_review.render_before_move,
                    )
                return await manual_review.materialize(
                    source,
                    target,
                    comicinfo_payload,
                    transfer_method=transfer_method,
                    progress_callback=progress_callback,
                )
        return bool(
            await asyncio.to_thread(
                materialize_cbz_with_comicinfo,
                source,
                target,
                comicinfo_payload,
                transfer_method=transfer_method,
                progress_callback=progress_callback,
            )
        )

    existing_library_file = getattr(prepared.issue, "__dict__", {}).get("library_file")
    if client_pack_member and existing_library_file is not None:
        raise ManualIssueImportError(status_code=409, detail="A pack issue is already owned.")

    async def require_separate_copy(*, target_path: Path, **_: Any) -> None:
        try:
            same = await asyncio.to_thread(prepared.source_path.samefile, target_path)
        except FileNotFoundError:
            same = prepared.source_path == await asyncio.to_thread(
                target_path.resolve, strict=False
            )
        if same:
            raise ManualIssueImportError(
                status_code=409,
                detail="The selected source is already at the library location. "
                "Choose a separate source file; the original was left unchanged.",
            )

    if separate_copy and existing_library_file is not None:
        await require_separate_copy(target_path=Path(existing_library_file.file_path))
    manual_review = (
        await _manual_transfer_review(
            session, prepared.source_path, allow_resource_safety_exception
        )
        if check_manual_transfer
        else None
    )
    if manual_approval is not None and editor is not None:
        current_file_id = existing_library_file.id if existing_library_file is not None else None
        if manual_approval.replace_file_id != current_file_id:
            raise ManualIssueImportError(
                status_code=409,
                detail="Review and confirm the current file replacement before importing.",
            )
    if restore_only and existing_library_file is not None:
        raise ManualIssueImportError(
            status_code=409, detail="A library copy already exists. Preview recovery again."
        )

    async def before_placement(*, target_path: Path, **_: Any) -> None:
        if download_proof is not None:
            await download_proof.recheck(prepared.source_path)
        if checked_source is not None:
            await asyncio.to_thread(
                require_same_manual_source, prepared.source_path, checked_source
            )
        if separate_copy:
            await require_separate_copy(target_path=target_path)

    library_file = await register_library_file(
        session,
        source_path=prepared.source_path,
        issue=prepared.issue,
        confidence=download_proof.confidence if download_proof else MatchConfidence.MANUAL,
        move_to_library=True,
        library_root_id=preferred_managed_root_id(prepared.issue.series),
        loaded_issue=prepared.issue,
        ingest_policy=prepared.ingest_policy,
        transfer_method="copy" if copy_source else None,
        placement_started_callback=before_placement
        if checked_source is not None or separate_copy or download_proof is not None
        else None,
        comicinfo_payload={} if paired else None,
        allow_resource_safety_exception=allow_resource_safety_exception,
        transfer_progress_callback=transfer_progress_callback,
        converter=converter,
        comicinfo_progress_callback=comicinfo_progress_callback,
        comicinfo_materializer=legacy_materializer
        if legacy_materializer and not paired
        else materialize_cbz_with_progress,
        strict_import_target=restore_only
        or ((separate_copy or editor is not None) and existing_library_file is None),
        reviewed_replacement_signature=reviewed.replacement_signature if reviewed else None,
        reviewed_import_target=reviewed_target,
        replace_existing_library_file=not restore_only and existing_library_file is not None,
        replacement_trash_dir=await resolve_configured_utility_trash_dir(session)
        if existing_library_file is not None
        else None,
    )
    if paired:
        library_file.has_comicinfo = True
        if projection:
            from pullbox.services.acquisition_projection import record_projection

            source_plan = staged_pack_member.plan if staged_pack_member else plan
            assert source_plan is not None
            record_projection(library_file, source_plan.metadata, digest, projection)
    if manual_review is not None:
        manual_review.record(library_file)

    if (
        editor is not None
        and reviewed is not None
        and (manual_approval is None or reviewed.editor_changed)
        and plan is not None
    ):
        from pullbox.services.archive_metadata_binding import (
            lock_archive_metadata_binding,
            read_archive_metadata_binding,
            revalidate_archive_metadata_binding,
        )
        from pullbox.services.archive_metadata_finalization import apply_bound_archive_metadata

        await session.flush()
        binding = await read_archive_metadata_binding(
            session, library_file.id, expected_issue_id=prepared.issue_id
        )
        await lock_archive_metadata_binding(session, binding)
        await revalidate_archive_metadata_binding(session, binding)
        if binding.metadata != plan.metadata:
            raise ManualIssueImportError(
                status_code=409,
                detail="Issue metadata changed after preview. Review the library copy.",
            )
        await apply_bound_archive_metadata(
            session,
            binding,
            reviewed.series,
            reviewed.issue,
            issue_only=manual_approval is not None,
        )

    return ManualIssueImportResult(
        issue_id=prepared.issue_id,
        library_file=library_file,
        ingest_policy=replace(prepared.ingest_policy, post_processing_method="copy")
        if copy_source
        else prepared.ingest_policy,
    )
