"""Background ComicInfo enrichment for fast collection imports."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import or_
from sqlalchemy import select as sa_select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import joinedload

from pullbox.core.library_file_ownership import build_managed_placement_signature
from pullbox.core.metadata_identity import MetadataSource
from pullbox.core.sqlite_lock import (
    SQLITE_LOCK_RETRY_ATTEMPTS,
    is_sqlite_locked_error,
    sqlite_lock_retry_delay,
)
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication
from pullbox.models.import_job import (
    ImportControlRequest,
    ImportedFile,
    ImportedFileStatus,
    ImportJob,
    ImportJobStatus,
)
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile
from pullbox.models.series import Series
from pullbox.services.import_comicinfo_metadata import is_retryable_provider_error
from pullbox.services.import_comicinfo_pair import ImportPairReviewError, render_open_import_pair
from pullbox.services.import_file_preparation import apply_comicinfo_to_imported_artifact
from pullbox.services.import_metadata_priority import wait_for_comicinfo_turn
from pullbox.services.import_metadata_progress import track_import_metadata_progress
from pullbox.services.metadata_sources import read_source_policies
from pullbox.utilities.comicinfo import embed_comicinfo_in_cbz

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from pullbox.providers.base import IssueMetadata

logger = structlog.get_logger(__name__)

COMICINFO_ENRICHMENT_DIAGNOSTIC_KEY = "comicinfo_enrichment"
COMICVINE_BULK_BATCH_SIZE = 5_000
COMICINFO_FILE_BATCH_SIZE = 200

ImportComicInfoBuildPayload = Callable[..., Awaitable[dict[str, Any]]]
ImportComicInfoApply = Callable[[Path, dict[str, Any]], Any]
ImportComicInfoLogEvent = Callable[..., Awaitable[None]]
type ImportComicInfoPrefetch = Callable[[list[int]], Awaitable[dict[int, IssueMetadata]]]
type ImportMetadataWriter = Callable[[int, Mapping[int, IssueMetadata]], Awaitable[bool]]

comicinfo_enrichment_tasks: set[asyncio.Task[None]] = set()
_comicinfo_enrichment_semaphore: asyncio.Semaphore | None = None
_comicinfo_enrichment_semaphore_loop: asyncio.AbstractEventLoop | None = None


@dataclass(frozen=True)
class PreparedComicInfoEnrichment:
    """Database-independent inputs for one deferred archive rewrite."""

    artifact_path: Path
    payload: dict[str, Any]
    library_file_id: int
    library_file_name: str
    issue_id: int
    issue_cv_id: int | None
    output_signature: dict[str, int | str] | None = None


def apply_deferred_comicinfo(path: Path, payload: dict[str, Any]) -> dict[str, int | str] | None:
    """Hash the private output, never a later observation of the library path."""
    signature: dict[str, int | str] = {}

    def capture(stage: Path) -> None:
        signature.update(build_managed_placement_signature(stage))
        signature["resolved_path"] = str(path)

    apply_comicinfo_to_imported_artifact(
        path,
        payload,
        embedder=partial(
            embed_comicinfo_in_cbz, pair_renderer=render_open_import_pair, before_publish=capture
        ),
    )
    return signature or None


def reset_comicinfo_enrichment_gate() -> None:
    """Reset the app-local ComicInfo enrichment lane for tests and loop restarts."""
    global _comicinfo_enrichment_semaphore, _comicinfo_enrichment_semaphore_loop
    _comicinfo_enrichment_semaphore = None
    _comicinfo_enrichment_semaphore_loop = None


def comicinfo_enrichment_gate() -> asyncio.Semaphore:
    """Return the app-local lane for deferred ComicInfo metadata refreshes."""
    global _comicinfo_enrichment_semaphore, _comicinfo_enrichment_semaphore_loop

    loop = asyncio.get_running_loop()
    if _comicinfo_enrichment_semaphore is None or _comicinfo_enrichment_semaphore_loop is not loop:
        _comicinfo_enrichment_semaphore = asyncio.Semaphore(1)
        _comicinfo_enrichment_semaphore_loop = loop
    return _comicinfo_enrichment_semaphore


def schedule_import_comicinfo_enrichment(
    session_factory: async_sessionmaker[AsyncSession] | None,
    *,
    job_id: int,
    build_comicinfo_payload: ImportComicInfoBuildPayload,
    apply_comicinfo: ImportComicInfoApply,
    log_event: ImportComicInfoLogEvent,
    prefetch_issue_metadata: ImportComicInfoPrefetch | None = None,
    metadata_writer: ImportMetadataWriter | None = None,
) -> None:
    """Queue deferred issue metadata and ComicInfo rewrites after Step 4 completes."""
    if session_factory is None:
        return

    async def run_enrichment() -> None:
        try:
            await run_import_comicinfo_enrichment(
                session_factory,
                job_id=job_id,
                build_comicinfo_payload=build_comicinfo_payload,
                apply_comicinfo=apply_comicinfo,
                log_event=log_event,
                prefetch_issue_metadata=prefetch_issue_metadata,
                metadata_writer=metadata_writer,
            )
        except Exception as exc:
            logger.warning(
                "import_comicinfo_enrichment_failed",
                job_id=job_id,
                error=str(exc),
            )

    task = asyncio.create_task(run_enrichment())
    comicinfo_enrichment_tasks.add(task)
    task.add_done_callback(comicinfo_enrichment_tasks.discard)


async def run_pending_import_comicinfo_enrichment(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    build_comicinfo_payload: ImportComicInfoBuildPayload,
    apply_comicinfo: ImportComicInfoApply,
    log_event: ImportComicInfoLogEvent,
    prefetch_issue_metadata: ImportComicInfoPrefetch | None = None,
    metadata_writer: ImportMetadataWriter | None = None,
) -> int:
    """Refresh deferred ComicInfo metadata for all completed jobs with pending rows."""
    from pullbox.tasks.import_archive_recovery import recover_import_archive_publications

    async with comicinfo_enrichment_gate(), session_factory() as session:
        await recover_import_archive_publications(session)
    pending_job_ids = await _load_pending_import_job_ids(session_factory)
    for job_id in pending_job_ids:
        await run_import_comicinfo_enrichment(
            session_factory,
            job_id=job_id,
            build_comicinfo_payload=build_comicinfo_payload,
            apply_comicinfo=apply_comicinfo,
            log_event=log_event,
            prefetch_issue_metadata=prefetch_issue_metadata,
            metadata_writer=metadata_writer,
        )
    return len(pending_job_ids)


async def run_import_comicinfo_enrichment(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: int,
    build_comicinfo_payload: ImportComicInfoBuildPayload,
    apply_comicinfo: ImportComicInfoApply,
    log_event: ImportComicInfoLogEvent,
    prefetch_issue_metadata: ImportComicInfoPrefetch | None = None,
    metadata_writer: ImportMetadataWriter | None = None,
) -> None:
    """Refresh deferred ComicInfo metadata for imported files in one import job."""
    async with (
        track_import_metadata_progress(session_factory, job_ids=[job_id]),
        comicinfo_enrichment_gate(),
    ):
        await _run_import_comicinfo_enrichment_while_fenced(
            session_factory,
            job_id=job_id,
            build_comicinfo_payload=build_comicinfo_payload,
            apply_comicinfo=apply_comicinfo,
            log_event=log_event,
            prefetch_issue_metadata=prefetch_issue_metadata,
            metadata_writer=metadata_writer,
        )


async def _run_import_comicinfo_enrichment_while_fenced(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: int,
    build_comicinfo_payload: ImportComicInfoBuildPayload,
    apply_comicinfo: ImportComicInfoApply,
    log_event: ImportComicInfoLogEvent,
    prefetch_issue_metadata: ImportComicInfoPrefetch | None = None,
    metadata_writer: ImportMetadataWriter | None = None,
) -> None:
    """Run one job while holding the process-local filesystem mutation fence."""
    from pullbox.tasks.import_archive_recovery import recover_import_archive_publications

    async with session_factory() as session:
        await recover_import_archive_publications(session, job_id=job_id)
    if not await _import_job_is_completed(session_factory, job_id=job_id):
        return
    pending_ids = await _load_pending_imported_file_ids(session_factory, job_id=job_id)
    async for imported_file_id, prefetched in _enrichment_inputs(
        session_factory,
        job_id=job_id,
        pending_ids=pending_ids,
        prefetch=prefetch_issue_metadata,
        paired=metadata_writer is not None,
    ):
        await wait_for_comicinfo_turn()
        try:
            if metadata_writer is not None and await metadata_writer(imported_file_id, prefetched):
                continue
            prepared = await _prepare_pending_imported_file_with_retry(
                session_factory,
                imported_file_id=imported_file_id,
                build_comicinfo_payload=build_comicinfo_payload,
            )
            if prepared is None:
                continue
            if not await _import_job_is_completed(session_factory, job_id=job_id):
                return

            if inspect.iscoroutinefunction(apply_comicinfo):
                apply_result = await apply_comicinfo(prepared.artifact_path, prepared.payload)
            else:
                apply_result = await asyncio.to_thread(
                    apply_comicinfo,
                    prepared.artifact_path,
                    prepared.payload,
                )
                if inspect.isawaitable(apply_result):
                    apply_result = await apply_result
            if isinstance(apply_result, dict):
                prepared = replace(prepared, output_signature=apply_result)

            await _mark_pending_file_complete_with_retry(
                session_factory,
                job_id=job_id,
                imported_file_id=imported_file_id,
                prepared=prepared,
                log_event=log_event,
            )
        except Exception as exc:
            if metadata_writer is not None and not await _import_job_is_completed(
                session_factory, job_id=job_id
            ):
                return
            if is_retryable_provider_error(exc):
                logger.warning(
                    "import_comicinfo_enrichment_deferred_for_provider",
                    job_id=job_id,
                    imported_file_id=imported_file_id,
                    error=str(exc),
                )
                break
            await _mark_pending_file_failed(
                session_factory,
                job_id=job_id,
                imported_file_id=imported_file_id,
                error=str(exc),
                log_event=log_event,
                review_details=exc.diagnostics()
                if isinstance(exc, ImportPairReviewError)
                else None,
            )


async def _enrichment_inputs(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: int,
    pending_ids: list[int],
    prefetch: ImportComicInfoPrefetch | None,
    paired: bool,
) -> AsyncIterator[tuple[int, Mapping[int, IssueMetadata]]]:
    """Consume each bounded batch before fetching more full provider metadata."""
    size = min(COMICINFO_FILE_BATCH_SIZE, COMICVINE_BULK_BATCH_SIZE)
    for start in range(0, len(pending_ids), size):
        if not await _import_job_is_completed(session_factory, job_id=job_id):
            return
        file_ids = pending_ids[start : start + size]
        enabled = True
        if paired:
            async with session_factory() as session:
                enabled = any(
                    policy.source is MetadataSource.COMICVINE_API and policy.enabled
                    for policy in await read_source_policies(session)
                )
        metadata: dict[int, IssueMetadata] = {}
        if prefetch is not None and enabled:
            provider_ids = await _load_pending_issue_cv_ids(
                session_factory, job_id=job_id, imported_file_ids=file_ids
            )
            if provider_ids:
                await wait_for_comicinfo_turn()
                try:
                    metadata = await prefetch(provider_ids)
                except Exception as exc:
                    logger.warning(
                        "import_comicinfo_metadata_batch_prefetch_failed",
                        job_id=job_id,
                        issue_count=len(provider_ids),
                        error=str(exc),
                    )
                    if paired:
                        # Do not report a sparse paired write as complete after a failed fetch.
                        return
        for file_id in file_ids:
            yield file_id, metadata


async def _import_job_is_completed(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: int,
) -> bool:
    """Read durable job state at a filesystem safe boundary."""
    async with session_factory() as session:
        status = await session.scalar(
            sa_select(ImportJob.status).where(
                ImportJob.id == job_id, ImportJob.control_request == ImportControlRequest.NONE
            )
        )
        await session.rollback()
    return status is ImportJobStatus.COMPLETED


async def _load_pending_imported_file_ids(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: int,
) -> list[int]:
    async with session_factory() as session:
        result = await session.execute(
            sa_select(ImportedFile.id)
            .join(ImportJob, ImportedFile.import_job_id == ImportJob.id)
            .where(ImportedFile.import_job_id == job_id)
            .where(ImportJob.status == ImportJobStatus.COMPLETED)
            .where(ImportJob.control_request == ImportControlRequest.NONE)
            .where(ImportedFile.status == ImportedFileStatus.IMPORTED)
        )
        ids: list[int] = []
        for imported_file_id in result.scalars().all():
            imported_file = await session.get(ImportedFile, imported_file_id)
            if _is_pending_comicinfo_enrichment(imported_file):
                ids.append(int(imported_file_id))
        return ids


async def _load_pending_issue_cv_ids(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: int,
    imported_file_ids: list[int],
) -> list[int]:
    """Load current issue IDs after hydration, retaining legacy diagnostic fallback."""
    async with session_factory() as session:
        result = await session.execute(
            sa_select(ImportedFile.diagnostics, Issue.comicvine_id)
            .join(ImportJob, ImportedFile.import_job_id == ImportJob.id)
            .outerjoin(Issue, Issue.id == ImportedFile.matched_issue_id)
            .where(ImportedFile.import_job_id == job_id)
            .where(ImportedFile.id.in_(imported_file_ids))
            .where(ImportJob.status == ImportJobStatus.COMPLETED)
            .where(ImportJob.control_request == ImportControlRequest.NONE)
            .where(ImportedFile.status == ImportedFileStatus.IMPORTED)
            .order_by(ImportedFile.id)
        )
        provider_ids: list[int] = []
        seen: set[int] = set()
        for diagnostics, current_provider_id in result.all():
            if not _is_pending_comicinfo_enrichment_diagnostics(diagnostics):
                continue
            details = diagnostics.get(COMICINFO_ENRICHMENT_DIAGNOSTIC_KEY, {})
            raw_provider_id = (
                current_provider_id
                if current_provider_id is not None
                else details.get("issue_cv_id")
                if isinstance(details, dict)
                else None
            )
            if isinstance(raw_provider_id, bool) or not isinstance(raw_provider_id, (int, str)):
                continue
            try:
                provider_id = int(raw_provider_id)
            except (TypeError, ValueError):
                continue
            if provider_id <= 0 or provider_id in seen:
                continue
            seen.add(provider_id)
            provider_ids.append(provider_id)
        return provider_ids


async def _load_pending_import_job_ids(
    session_factory: async_sessionmaker[AsyncSession],
) -> list[int]:
    async with session_factory() as session:
        result = await session.execute(
            sa_select(ImportedFile.import_job_id, ImportedFile.diagnostics)
            .join(ImportJob, ImportedFile.import_job_id == ImportJob.id)
            .where(ImportJob.status == ImportJobStatus.COMPLETED)
            .where(ImportJob.control_request == ImportControlRequest.NONE)
            .where(ImportedFile.status == ImportedFileStatus.IMPORTED)
            .order_by(ImportedFile.import_job_id)
        )
        ids: list[int] = []
        seen: set[int] = set()
        for job_id, diagnostics in result.all():
            if int(job_id) in seen or not _is_pending_comicinfo_enrichment_diagnostics(diagnostics):
                continue
            seen.add(int(job_id))
            ids.append(int(job_id))
        return ids


def _is_pending_comicinfo_enrichment(imported_file: ImportedFile | None) -> bool:
    if imported_file is None:
        return False
    return _is_pending_comicinfo_enrichment_diagnostics(imported_file.diagnostics)


def _is_pending_comicinfo_enrichment_diagnostics(diagnostics: Any) -> bool:
    diagnostics = diagnostics if isinstance(diagnostics, dict) else {}
    details = diagnostics.get(COMICINFO_ENRICHMENT_DIAGNOSTIC_KEY)
    return isinstance(details, dict) and details.get("status") == "pending"


async def _prepare_pending_imported_file_with_retry(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    imported_file_id: int,
    build_comicinfo_payload: ImportComicInfoBuildPayload,
) -> PreparedComicInfoEnrichment | None:
    """Prepare metadata and commit it before any archive mutation begins."""
    for attempt in range(1, SQLITE_LOCK_RETRY_ATTEMPTS + 1):
        async with session_factory() as session:
            try:
                prepared = await _prepare_pending_imported_file(
                    session,
                    imported_file_id=imported_file_id,
                    build_comicinfo_payload=build_comicinfo_payload,
                )
                await session.commit()
                return prepared
            except OperationalError as exc:
                await session.rollback()
                if not is_sqlite_locked_error(exc):
                    raise
                if attempt == SQLITE_LOCK_RETRY_ATTEMPTS:
                    logger.warning(
                        "import_comicinfo_prepare_deferred_after_sqlite_lock",
                        imported_file_id=imported_file_id,
                        attempts=attempt,
                    )
                    return None
                delay_seconds = sqlite_lock_retry_delay(attempt)
                logger.warning(
                    "import_comicinfo_prepare_retrying_after_sqlite_lock",
                    imported_file_id=imported_file_id,
                    attempt=attempt,
                    max_attempts=SQLITE_LOCK_RETRY_ATTEMPTS,
                    delay_seconds=delay_seconds,
                )
            except Exception:
                await session.rollback()
                raise
        await asyncio.sleep(delay_seconds)
    return None


async def _prepare_pending_imported_file(
    session: AsyncSession,
    *,
    imported_file_id: int,
    build_comicinfo_payload: ImportComicInfoBuildPayload,
) -> PreparedComicInfoEnrichment | None:
    imported_file = await session.get(ImportedFile, imported_file_id)
    if not _is_pending_comicinfo_enrichment(imported_file):
        return None
    assert imported_file is not None
    job_status = await session.scalar(
        sa_select(ImportJob.status).where(
            ImportJob.id == imported_file.import_job_id,
            ImportJob.control_request == ImportControlRequest.NONE,
        )
    )
    if job_status is not ImportJobStatus.COMPLETED:
        return None

    details_value = imported_file.diagnostics.get(COMICINFO_ENRICHMENT_DIAGNOSTIC_KEY, {})
    details = details_value if isinstance(details_value, dict) else {}
    if details.get("requires_paired_writer"):
        # A queued paired retry must not fall back to a single-document rewrite.
        raise ImportPairReviewError
    recorded_library_file_id = _recorded_positive_int(details, "library_file_id")
    library_file_id = imported_file.library_file_id or recorded_library_file_id
    if library_file_id is None:
        raise ValueError("Deferred ComicInfo enrichment is missing library_file_id")
    if (
        imported_file.library_file_id is not None
        and recorded_library_file_id is not None
        and imported_file.library_file_id != recorded_library_file_id
    ):
        raise ValueError("Deferred ComicInfo target no longer matches its queued library file")

    library_file = await session.get(LibraryFile, int(library_file_id))
    if library_file is None:
        raise ValueError(f"Library file {library_file_id} no longer exists")

    reserved = await session.scalar(
        sa_select(ArchiveMetadataPublication.id)
        .where(
            or_(
                ArchiveMetadataPublication.active_file_id == library_file.id,
                ArchiveMetadataPublication.active_path_key
                == hashlib.sha256(os.fsencode(library_file.file_path)).hexdigest(),
            )
        )
        .limit(1)
    )
    if reserved is not None:
        logger.warning(
            "import_comicinfo_publication_pending",
            imported_file_id=imported_file_id,
            publication_id=reserved,
        )
        return None

    recorded_issue_id = _recorded_positive_int(details, "issue_id")
    expected_issue_id = imported_file.matched_issue_id or recorded_issue_id
    if expected_issue_id is not None and library_file.issue_id != expected_issue_id:
        raise ValueError("Deferred ComicInfo target no longer matches its queued issue")

    recorded_artifact_path = details.get("artifact_path")
    if (
        isinstance(recorded_artifact_path, str)
        and recorded_artifact_path
        and Path(library_file.file_path) != Path(recorded_artifact_path)
    ):
        raise ValueError("Deferred ComicInfo target no longer matches its queued artifact path")

    issue_id = expected_issue_id or library_file.issue_id
    if issue_id is None:
        raise ValueError("Deferred ComicInfo enrichment is missing issue_id")

    issue_result = await session.execute(
        sa_select(Issue)
        .options(joinedload(Issue.series).joinedload(Series.publisher))
        .where(Issue.id == int(issue_id))
    )
    issue = issue_result.scalars().first()
    if issue is None:
        raise ValueError(f"Issue {issue_id} no longer exists")
    recorded_issue_cv_id = _recorded_positive_int(details, "issue_cv_id")
    if recorded_issue_cv_id is not None and issue.comicvine_id != recorded_issue_cv_id:
        raise ValueError("Deferred ComicInfo target no longer matches its queued ComicVine issue")

    artifact_path = Path(library_file.file_path)
    payload = await build_comicinfo_payload(
        session,
        issue,
        source_path=artifact_path,
        defer_issue_enrichment=False,
        propagate_retryable_provider_errors=True,
    )
    return PreparedComicInfoEnrichment(
        artifact_path=artifact_path,
        payload=payload,
        library_file_id=library_file.id,
        library_file_name=library_file.file_name,
        issue_id=issue.id,
        issue_cv_id=issue.comicvine_id,
    )


def _recorded_positive_int(details: dict[str, Any], key: str) -> int | None:
    value = details.get(key)
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = int(value)
        except ValueError:
            return None
    else:
        return None
    return parsed if parsed > 0 else None


async def _mark_pending_file_complete_with_retry(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: int,
    imported_file_id: int,
    prepared: PreparedComicInfoEnrichment,
    log_event: ImportComicInfoLogEvent,
) -> bool:
    """Persist archive completion in a short, retryable transaction."""
    for attempt in range(1, SQLITE_LOCK_RETRY_ATTEMPTS + 1):
        async with session_factory() as session:
            try:
                imported_file = await session.get(ImportedFile, imported_file_id)
                if not _is_pending_comicinfo_enrichment(imported_file):
                    return True
                assert imported_file is not None

                library_file = await session.get(LibraryFile, prepared.library_file_id)
                if library_file is None:
                    raise ValueError(f"Library file {prepared.library_file_id} no longer exists")
                output = prepared.output_signature
                try:
                    artifact_stat = await asyncio.to_thread(prepared.artifact_path.lstat)
                except FileNotFoundError:
                    artifact_stat = None
                if output and (
                    not artifact_stat
                    or library_file.file_path != str(prepared.artifact_path)
                    or library_file.issue_id != prepared.issue_id
                    or imported_file.library_file_id not in (None, library_file.id)
                    or imported_file.matched_issue_id not in (None, prepared.issue_id)
                    or (output["device"], output["inode"], output["size"], output["mtime_ns"])
                    != (
                        artifact_stat.st_dev,
                        artifact_stat.st_ino,
                        artifact_stat.st_size,
                        artifact_stat.st_mtime_ns,
                    )
                ):
                    raise ValueError("The deferred ComicInfo output changed before registration.")
                if output:
                    library_file.file_hash = str(output["content_digest"])
                if artifact_stat is not None:
                    library_file.file_size = artifact_stat.st_size
                    library_file.file_modified_at = datetime.fromtimestamp(
                        artifact_stat.st_mtime,
                        tz=UTC,
                    )
                library_file.has_comicinfo = True
                _set_comicinfo_enrichment_status(
                    imported_file,
                    status="complete",
                    completed_at=datetime.now(UTC).isoformat(),
                    output_signature=output,
                    output_count=prepared.payload.get("Count") if output else None,
                )
                await log_event(
                    session,
                    job_id,
                    "DEBUG",
                    "import_file_comicinfo_enrichment_completed",
                    message=(
                        f"Deferred ComicInfo metadata refreshed: {prepared.library_file_name}"
                    ),
                    destination_path=str(prepared.artifact_path),
                    library_file_id=prepared.library_file_id,
                    issue_id=prepared.issue_id,
                    issue_cv_id=prepared.issue_cv_id,
                )
                await session.commit()
                return True
            except OperationalError as exc:
                await session.rollback()
                if not is_sqlite_locked_error(exc):
                    raise
                if attempt == SQLITE_LOCK_RETRY_ATTEMPTS:
                    logger.warning(
                        "import_comicinfo_completion_deferred_after_sqlite_lock",
                        imported_file_id=imported_file_id,
                        attempts=attempt,
                    )
                    return False
                delay_seconds = sqlite_lock_retry_delay(attempt)
                logger.warning(
                    "import_comicinfo_completion_retrying_after_sqlite_lock",
                    imported_file_id=imported_file_id,
                    attempt=attempt,
                    max_attempts=SQLITE_LOCK_RETRY_ATTEMPTS,
                    delay_seconds=delay_seconds,
                )
            except Exception:
                await session.rollback()
                raise
        await asyncio.sleep(delay_seconds)
    return False


async def _mark_pending_file_failed(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: int,
    imported_file_id: int,
    error: str,
    log_event: ImportComicInfoLogEvent,
    review_details: dict[str, object] | None = None,
) -> bool:
    """Record a non-transient failure without letting a lock abort the queue."""
    for attempt in range(1, SQLITE_LOCK_RETRY_ATTEMPTS + 1):
        async with session_factory() as session:
            try:
                imported_file = await session.get(ImportedFile, imported_file_id)
                if imported_file is None:
                    return True
                active_publication = await session.scalar(
                    sa_select(ArchiveMetadataPublication.id)
                    .where(
                        ArchiveMetadataPublication.active_file_id == imported_file.library_file_id,
                        ArchiveMetadataPublication.active_path_key.is_not(None),
                    )
                    .limit(1)
                )
                if active_publication is not None:
                    # Pending diagnostics are part of the immutable owner evidence.
                    # Changing them would prevent restart from settling publication.
                    logger.warning(
                        "import_metadata_publication_needs_recovery",
                        job_id=job_id,
                        imported_file_id=imported_file_id,
                        publication_id=active_publication,
                    )
                    return False
                _set_comicinfo_enrichment_status(
                    imported_file,
                    status="failed",
                    error=error,
                    failed_at=datetime.now(UTC).isoformat(),
                    **(
                        review_details
                        or (
                            {"requires_paired_writer": True}
                            if error == ImportPairReviewError.code
                            else {}
                        )
                    ),
                )
                await log_event(
                    session,
                    job_id,
                    "WARNING",
                    "import_file_comicinfo_enrichment_failed",
                    message=(
                        f"Deferred ComicInfo metadata refresh failed: {imported_file.file_name}"
                    ),
                    imported_file_id=imported_file.id,
                    error=error,
                )
                await session.commit()
                return True
            except OperationalError as exc:
                await session.rollback()
                if not is_sqlite_locked_error(exc):
                    raise
                if attempt == SQLITE_LOCK_RETRY_ATTEMPTS:
                    logger.warning(
                        "import_comicinfo_failure_status_deferred_after_sqlite_lock",
                        imported_file_id=imported_file_id,
                        attempts=attempt,
                    )
                    return False
                delay_seconds = sqlite_lock_retry_delay(attempt)
                logger.warning(
                    "import_comicinfo_failure_status_retrying_after_sqlite_lock",
                    imported_file_id=imported_file_id,
                    attempt=attempt,
                    max_attempts=SQLITE_LOCK_RETRY_ATTEMPTS,
                    delay_seconds=delay_seconds,
                )
            except Exception:
                await session.rollback()
                raise
        await asyncio.sleep(delay_seconds)
    return False


def _set_comicinfo_enrichment_status(
    imported_file: ImportedFile,
    *,
    status: str,
    **updates: Any,
) -> None:
    diagnostics = dict(imported_file.diagnostics or {})
    details = dict(diagnostics.get(COMICINFO_ENRICHMENT_DIAGNOSTIC_KEY) or {})
    details.update({"status": status, **updates})
    diagnostics[COMICINFO_ENRICHMENT_DIAGNOSTIC_KEY] = details
    imported_file.diagnostics = diagnostics
