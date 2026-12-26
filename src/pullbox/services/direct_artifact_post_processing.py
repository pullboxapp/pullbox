"""Adapter from direct quarantine into Pullbox's existing ingest pipeline."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.orm import joinedload

from pullbox.config import get_settings
from pullbox.core.exceptions import JobCancelledError
from pullbox.core.issue_numbers import format_issue_number
from pullbox.core.library_file_ownership import build_managed_placement_signature
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.models.series import Series
from pullbox.services.direct_artifact_pack import (
    DirectArtifactPackError,
    extract_same_series_issue_files,
)
from pullbox.services.direct_artifact_quarantine import validate_direct_artifact
from pullbox.services.download_identity import FileIdentityError, verify_comic
from pullbox.services.issue_import_service import (
    ManualIssueImportResult,
    execute_manual_issue_import,
    prepare_manual_issue_import,
)
from pullbox.services.managed_comicinfo_review import ManagedComicInfoReview
from pullbox.tasks.download_task import _run_post_processing

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from sqlalchemy.ext.asyncio import AsyncSession


class _PostProcessor(Protocol):
    def __call__(
        self,
        session: Any,
        download: Any,
        *,
        resolve_local_path: Any,
        cleanup_source: bool,
        allow_resource_safety_exception: bool,
    ) -> Awaitable[None]: ...


@dataclass(frozen=True, slots=True)
class _DirectClient:
    value: str = "direct"
    is_torrent: bool = False
    is_usenet: bool = False


@dataclass(slots=True)
class _DirectPostProcessingRecord:
    """Ephemeral download-shaped adapter; it is never added to the database."""

    source_owned_by_quarantine = True

    id: int
    issue_id: int
    title: str
    downloaded_path: str
    replace_existing_file: bool
    download_client: _DirectClient
    download_url: str
    state: DownloadState
    original_name: str | None = None
    final_path: str | None = None
    imported_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class DirectPostProcessingResult:
    """Library linkage returned by the unchanged post-processing pipeline."""

    library_file_id: int
    final_path: Path
    imported_issue_ids: tuple[int, ...] = ()


async def run_direct_artifact_post_processing(
    session: AsyncSession,
    *,
    acquisition_id: int,
    download_history_id: int,
    issue_id: int,
    source_path: Path,
    replace_existing_file: bool,
    allow_resource_safety_exception: bool = False,
    post_processor: _PostProcessor | None = None,
    cancel_event: asyncio.Event | None = None,
) -> DirectPostProcessingResult:
    """Process one quarantined comic without client path mapping or cleanup."""
    if acquisition_id < 1 or download_history_id < 1 or issue_id < 1:
        raise ValueError("Direct acquisition, download history, and issue IDs must be positive.")
    record = _DirectPostProcessingRecord(
        id=download_history_id,
        issue_id=issue_id,
        title=source_path.name,
        downloaded_path=str(source_path),
        replace_existing_file=replace_existing_file,
        download_client=_DirectClient(),
        download_url=f"direct://attempt/{acquisition_id}",
        state=DownloadState.COMPLETED,
    )
    from pullbox.config import get_settings
    from pullbox.core.library_policy import load_library_ingest_policy

    paired = (
        post_processor is None
        and get_settings().metadata_paired_direct_writer_enabled
        and (await load_library_ingest_policy(session)).update_embedded_comicinfo_from_match
    )
    if post_processor is None:
        from pullbox.models.direct_acquisition import DirectAcquisitionAttempt
        from pullbox.services.direct_paired_metadata import DirectMetadataReviewError

        attempt = await session.get(DirectAcquisitionAttempt, acquisition_id)
        if attempt is not None and attempt.issue_id == issue_id:
            record.title = str((attempt.candidate_snapshot or {}).get("display_title") or "")
            info = (attempt.plan_snapshot or {}).get("comic_basename")
            if (
                isinstance(info, dict)
                and isinstance(info.get("name"), str)
                and any(
                    item.is_selected
                    and item.id == info.get("artifact_id")
                    and item.quarantine_path == str(source_path)
                    for item in attempt.artifact_attempts
                )
            ):
                record.original_name = info["name"]
        if (
            not paired
            and attempt is not None
            and (attempt.plan_snapshot or {}).get("paired_metadata_copy")
        ):
            raise DirectMetadataReviewError(
                "This download still needs paired metadata review. Re-enable direct paired "
                "writing and embedded metadata updates, then retry. Its managed copy is unchanged."
            )
    if paired:
        from pullbox.services.direct_paired_metadata import prepare_direct_handoff

        handoff = await prepare_direct_handoff(
            session,
            acquisition_id=acquisition_id,
            download_id=download_history_id,
            issue_id=issue_id,
            source_path=source_path,
            allow_resource_safety_exception=allow_resource_safety_exception,
            cancel_event=cancel_event,
        )
        record.final_path = handoff.final_path
        await _run_post_processing(
            session,
            cast("Any", record),
            resolve_local_path=_resolve_direct_source,
            cleanup_source=False,
            allow_resource_safety_exception=allow_resource_safety_exception,
            metadata_finisher=handoff.finish,
        )
    else:
        processor = post_processor or cast("_PostProcessor", _run_post_processing)
        await processor(
            session,
            record,
            resolve_local_path=_resolve_direct_source,
            cleanup_source=False,
            allow_resource_safety_exception=allow_resource_safety_exception,
        )
    await session.flush()
    result = await session.execute(select(LibraryFile).where(LibraryFile.issue_id == issue_id))
    library_file = result.scalar_one_or_none()
    if library_file is None:
        raise RuntimeError("Direct artifact post-processing did not register a library file.")
    final_path = Path(library_file.file_path)
    await asyncio.to_thread(
        _materialize_library_symlink,
        final_path,
        source_path,
    )
    record.imported_at = datetime.now(UTC)
    return DirectPostProcessingResult(
        library_file_id=library_file.id,
        final_path=final_path,
        imported_issue_ids=(issue_id,),
    )


async def run_direct_artifact_pack_post_processing(
    session: AsyncSession,
    *,
    acquisition_id: int,
    download_history_id: int,
    issue_id: int,
    source_path: Path,
    expected_issue_numbers: frozenset[str],
    replace_existing_file: bool,
    allow_resource_safety_exception: bool = False,
    cancel_event: asyncio.Event | None = None,
) -> DirectPostProcessingResult:
    """Import separable same-series pack members through normal issue ingestion."""
    if acquisition_id < 1 or download_history_id < 1 or issue_id < 1:
        raise ValueError("Direct acquisition, download history, and issue IDs must be positive.")
    initiating_issue_result = await session.execute(
        select(Issue)
        .options(joinedload(Issue.series).joinedload(Series.publisher))
        .where(Issue.id == issue_id)
    )
    initiating_issue = initiating_issue_result.unique().scalar_one_or_none()
    if initiating_issue is None:
        raise RuntimeError("The target issue for this direct-download pack no longer exists.")

    from pullbox.services.direct_paired_metadata import prepare_direct_handoff

    handoff = (
        await prepare_direct_handoff(
            session,
            acquisition_id=acquisition_id,
            download_id=download_history_id,
            issue_id=issue_id,
            source_path=source_path,
            allow_resource_safety_exception=allow_resource_safety_exception,
            cancel_event=cancel_event,
        )
        if get_settings().metadata_paired_direct_writer_enabled or allow_resource_safety_exception
        else None
    )
    from pullbox.services.search_targets import active_issue_download

    # Direct packs have their own overlap reconciliation after verified completion.
    # A retained attempt is not a reason to skip a wanted, still-unowned member.
    eligible_sibling = and_(
        Issue.status.in_((IssueStatus.WANTED, IssueStatus.DOWNLOADING)),
        Issue.manual_skip.is_(False),
        ~active_issue_download().where(
            DownloadHistory.download_client != DownloadClientType.DIRECT
        ),
        ~exists().where(
            PendingMatch.issue_id == Issue.id,
            PendingMatch.status == PendingMatchStatus.PENDING,
            ~PendingMatch.download_url.startswith("pullbox-direct://attempt/"),
        ),
    )
    issues_result = await session.execute(
        select(Issue)
        .options(
            joinedload(Issue.series).joinedload(Series.publisher),
            joinedload(Issue.library_file),
        )
        .where(
            Issue.series_id == initiating_issue.series_id,
            or_(Issue.id == issue_id, eligible_sibling),
        )
    )
    candidates = list(issues_result.unique().scalars())
    overlapping = {
        item.id
        for item in candidates
        if item.id != issue_id and item.status == IssueStatus.DOWNLOADING
    }
    eligible_ids = {issue_id}
    if overlapping:
        from pullbox.models.direct_acquisition import (
            DirectAcquisitionAttempt,
            DirectAcquisitionState,
        )
        from pullbox.services.direct_acquisition_executor import _selected_pack_coverage

        # The direct history adapter marks a wanted issue as DOWNLOADING while
        # staging. Only an identical verified pack already staging may overlap.
        attempts = await session.scalars(
            select(DirectAcquisitionAttempt).where(
                DirectAcquisitionAttempt.issue_id.in_(overlapping),
                DirectAcquisitionAttempt.state == DirectAcquisitionState.POST_PROCESSING,
                DirectAcquisitionAttempt.replace_existing_file.is_(False),
            )
        )
        eligible_ids.update(
            attempt.issue_id
            for attempt in attempts
            if _selected_pack_coverage(attempt) == expected_issue_numbers
        )
    issue_by_number = {
        (
            getattr(issue, "issue_number_text", None) or format_issue_number(issue.issue_number)
        ): issue
        for issue in candidates
        if issue.id in eligible_ids or issue.status == IssueStatus.WANTED
    }
    required_numbers = frozenset(
        number
        for number, candidate in issue_by_number.items()
        if number in expected_issue_numbers
        and (
            getattr(candidate, "library_file", None) is None
            or (candidate.id == issue_id and replace_existing_file)
        )
    )
    if not required_numbers:
        raise RuntimeError("No wanted issues in this direct-download pack can be imported.")
    member_names: dict[str, str] = {}
    extracted_paths = await asyncio.to_thread(
        extract_same_series_issue_files,
        source_path,
        member_names=member_names,
        destination=source_path.parent / "pack-members",
        expected_issue_numbers=expected_issue_numbers,
        required_issue_numbers=required_numbers,
        expected_series_titles=frozenset(
            (initiating_issue.series.title, *(initiating_issue.series.alternate_names or []))
        ),
    )
    prepared_imports = []
    originals = {}
    for issue_number_text, file_path in sorted(extracted_paths.items()):
        candidate = issue_by_number.get(issue_number_text)
        if candidate is None:
            continue
        has_existing_file = getattr(candidate, "library_file", None) is not None
        if has_existing_file and (candidate.id != issue_id or not replace_existing_file):
            continue
        if allow_resource_safety_exception:
            await validate_direct_artifact(session, file_path, allow_resource_safety_exception=True)
        else:
            await validate_direct_artifact(session, file_path)
        originals[candidate.id] = member_names.get(issue_number_text)
        prepared_imports.append(
            await prepare_manual_issue_import(
                session,
                issue_id=candidate.id,
                file_path=str(file_path),
                move_to_library=True,
            )
        )
    if not prepared_imports:
        raise RuntimeError("No wanted issues in this direct-download pack can be imported.")

    async def check_cancelled() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise JobCancelledError("Direct pack import cancelled")

    from pullbox.services.catalog_count_sync import record_pack_output
    from pullbox.services.direct_pack_paired_metadata import stage_direct_pack_metadata

    imported_results: list[ManualIssueImportResult] = []
    async with AsyncExitStack() as stack:
        staged_members = (
            await stack.enter_async_context(
                stage_direct_pack_metadata(
                    session,
                    prepared_imports,
                    source_path,
                    handoff=handoff,
                    allow_resource_safety_exception=allow_resource_safety_exception,
                    cancellation_check=check_cancelled,
                )
            )
            if get_settings().metadata_paired_direct_writer_enabled
            else {}
        )
        try:
            proofs = {
                item.issue_id: await verify_comic(
                    session,
                    item.issue,
                    item.source_path,
                    name=originals[item.issue_id],
                    size_approved=allow_resource_safety_exception,
                )
                for item in prepared_imports
            }
        except FileIdentityError as exc:
            raise DirectArtifactPackError(
                code="direct_pack_member_metadata", message=str(exc)
            ) from exc
        try:
            for prepared in prepared_imports:
                await check_cancelled()
                member = staged_members.get(prepared.issue_id)
                output = member.output_signature if member else {}

                def capture(stage: Path, proof: dict[str, int | str] = output) -> None:
                    proof.update(build_managed_placement_signature(stage))

                review = ManagedComicInfoReview(before_publish=capture)
                legacy_embed = (
                    member is None and prepared.ingest_policy.update_embedded_comicinfo_from_match
                )
                imported = await execute_manual_issue_import(
                    session,
                    prepared,
                    use_paired_metadata=False,
                    operator_selected_file=False,
                    download_proof=proofs[prepared.issue_id],
                    staged_pack_member=member,
                    legacy_materializer=review.materialize if legacy_embed else None,
                    preserve_source=legacy_embed,
                    cancellation_check=check_cancelled,
                    allow_resource_safety_exception=allow_resource_safety_exception,
                )
                imported_results.append(imported)
                review.record(imported.library_file)
                await asyncio.to_thread(
                    _materialize_library_symlink,
                    Path(imported.library_file.file_path),
                    prepared.source_path,
                )
                if output and not review.details:
                    record_pack_output(
                        imported.library_file, output, member.plan.metadata if member else None
                    )
            await check_cancelled()
        except BaseException:
            # The executor rolls database state back. Remove any files copied before a later
            # member failed so a rejected pack never leaves partial library artifacts behind.
            for result in imported_results:
                if result.issue_id not in staged_members:
                    await asyncio.to_thread(
                        Path(result.library_file.file_path).unlink, missing_ok=True
                    )
            raise
    primary_import_result = next(
        (result for result in imported_results if result.issue_id == issue_id),
        imported_results[0],
    )
    return DirectPostProcessingResult(
        library_file_id=primary_import_result.library_file.id,
        final_path=Path(primary_import_result.library_file.file_path),
        imported_issue_ids=tuple(result.issue_id for result in imported_results),
    )


async def _resolve_direct_source(
    _session: AsyncSession,
    download: _DirectPostProcessingRecord,
) -> str:
    return download.downloaded_path


def _materialize_library_symlink(final_path: Path, source_path: Path) -> None:
    """Replace a direct-import symlink before its quarantine target is removed."""
    if not final_path.is_symlink():
        return
    try:
        target = final_path.resolve(strict=True)
        source = source_path.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError("Direct artifact symlink target is unavailable.") from exc
    if target != source:
        return

    descriptor, temporary_name = tempfile.mkstemp(
        dir=final_path.parent,
        prefix=f".{final_path.name}.pullbox-direct-",
        suffix=".tmp",
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        shutil.copy2(source, temporary)
        os.replace(temporary, final_path)
    finally:
        temporary.unlink(missing_ok=True)
