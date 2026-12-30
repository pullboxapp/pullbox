"""Bounded follow-up and explicit retries for imported archive metadata writes."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import ColumnElement, String, and_, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from pullbox.config import get_settings
from pullbox.core.exceptions import NotFoundError, ValidationError
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication
from pullbox.models.import_job import (
    ImportControlRequest,
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportJob,
    ImportJobLog,
    ImportJobStatus,
)
from pullbox.models.issue import IssueStatus
from pullbox.models.library import LibraryFileStorageMode
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.services.library_mutation_coordination import lock_file_mutation_admission

PAGE_SIZE = 25


def _superseded_write() -> ColumnElement[bool]:
    """Only a later verified import can retire a detached write, never redirect it."""
    newer = aliased(ImportedFile)
    original = aliased(ImportedSeries)
    replacement = aliased(ImportedSeries)
    job = aliased(ImportJob)
    return and_(
        ImportedFile.library_file_id.is_(None),
        ImportedFile.matched_issue_cv_id.is_not(None),
        or_(
            ImportedFile.comicvine_issue_id.is_(None),
            ImportedFile.comicvine_issue_id == ImportedFile.matched_issue_cv_id,
        ),
        select(newer.id)
        .select_from(newer)
        .join(job, job.id == newer.import_job_id)
        .join(replacement, replacement.id == newer.import_series_id)
        .join(LibraryFile, LibraryFile.id == newer.library_file_id)
        .join(Issue, Issue.id == LibraryFile.issue_id)
        .join(IssueExternalIdentity, IssueExternalIdentity.issue_id == Issue.id)
        .join(Series, Series.id == Issue.series_id)
        .join(original, original.cv_id == Series.comicvine_id)
        .where(
            original.id == ImportedFile.import_series_id,
            original.import_job_id == ImportedFile.import_job_id,
            job.id != ImportedFile.import_job_id,
            job.status == ImportJobStatus.COMPLETED,
            replacement.import_job_id == job.id,
            replacement.series_id == Issue.series_id,
            newer.created_at > ImportedFile.created_at,
            newer.status == ImportedFileStatus.IMPORTED,
            newer.matched_issue_id == Issue.id,
            newer.matched_issue_cv_id == Issue.comicvine_id,
            Issue.status == IssueStatus.OWNED,
            Issue.comicvine_id == ImportedFile.matched_issue_cv_id,
            IssueExternalIdentity.identity_namespace == "comicvine",
            IssueExternalIdentity.external_id == cast(Issue.comicvine_id, String),
            IssueExternalIdentity.verification_state == "verified",
        )
        .correlate(ImportedFile)
        .exists(),
    )


def _retry_problem(file: ImportedFile, library: LibraryFile | None) -> str | None:
    details = file.diagnostics.get("comicinfo_enrichment") or {}
    if library is None:
        return (
            "The original file is no longer linked. Check the current library before reimporting."
        )
    if (
        library.issue_id is None
        or library.issue_id != file.matched_issue_id
        or library.storage_mode != LibraryFileStorageMode.MANAGED
        or details.get("library_file_id", library.id) != library.id
        or details.get("issue_id", library.issue_id) != library.issue_id
        or details.get("artifact_path", library.file_path) != library.file_path
    ):
        return "The original file or issue link has changed. Review the current library match."
    path = Path(library.file_path)
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        return "The original file is unavailable. Check the library mount and rescan the series."
    return None


def failed_metadata_write_filter() -> ColumnElement[bool]:
    return and_(
        ImportedFile.status == ImportedFileStatus.IMPORTED,
        ImportedFile.diagnostics["comicinfo_enrichment"]["status"].as_string() == "failed",
        ~_superseded_write(),
    )


async def count_failed_metadata_writes(session: AsyncSession, job_id: int) -> int:
    return int(
        await session.scalar(
            select(func.count())
            .select_from(ImportedFile)
            .where(
                ImportedFile.import_job_id == job_id,
                failed_metadata_write_filter(),
            )
        )
        or 0
    )


async def outstanding_metadata_write_counts(session: AsyncSession, job_id: int) -> dict[str, int]:
    """Count unfinished archive updates without loading individual file diagnostics."""
    status = ImportedFile.diagnostics["comicinfo_enrichment"]["status"].as_string()
    outcome = case((and_(status == "failed", _superseded_write()), "superseded"), else_=status)
    rows = await session.execute(
        select(outcome.label("outcome"), func.count())
        .where(
            ImportedFile.import_job_id == job_id,
            ImportedFile.status == ImportedFileStatus.IMPORTED,
            status.in_(("pending", "failed")),
        )
        .group_by("outcome")
    )
    return {state: count for state, count in rows}


async def load_metadata_write_follow_up(
    session: AsyncSession,
    job_id: int,
    *,
    page: int = 1,
) -> dict[str, object]:
    job = await session.get(ImportJob, job_id)
    if job is None or job.archived_at is not None:
        raise NotFoundError("ImportJob", job_id)
    total = await count_failed_metadata_writes(session, job_id)
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(page, 1), pages)
    files = list(
        await session.scalars(
            select(ImportedFile)
            .where(
                ImportedFile.import_job_id == job_id,
                failed_metadata_write_filter(),
            )
            .order_by(ImportedFile.id)
            .offset((page - 1) * PAGE_SIZE)
            .limit(PAGE_SIZE)
        )
    )
    libraries = {
        row.id: row
        for row in await session.scalars(
            select(LibraryFile).where(
                LibraryFile.id.in_(
                    [file.library_file_id for file in files if file.library_file_id is not None]
                )
            )
        )
    }
    problems = await asyncio.to_thread(
        lambda: {
            file.id: _retry_problem(file, libraries.get(file.library_file_id or 0))
            for file in files
        }
    )
    return {
        "job": job,
        "metadata_problems": problems,
        "metadata_files": files,
        "metadata_total": total,
        "metadata_page": page,
        "metadata_pages": pages,
        "paired_retry_enabled": get_settings().metadata_paired_import_writer_enabled,
        "metadata_retry_allowed": job.status is ImportJobStatus.COMPLETED
        and job.control_request is ImportControlRequest.NONE,
    }


async def retry_import_metadata_write(
    session: AsyncSession,
    job_id: int,
    file_id: int,
    *,
    actor: str,
) -> bool:
    """Queue only failed metadata work; preserve placement and publication evidence.

    The caller commits before scheduling the existing background job. All file,
    identity and root checks still run in that job, never in the request's write
    transaction. This does not approve new file contents or change a match.
    """
    await lock_file_mutation_admission(session)
    job = await session.scalar(
        select(ImportJob)
        .where(ImportJob.id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if job is None or job.archived_at is not None:
        raise NotFoundError("ImportJob", job_id)
    if (
        job.status is not ImportJobStatus.COMPLETED
        or job.control_request is not ImportControlRequest.NONE
    ):
        raise ValidationError("This import is no longer ready for a metadata retry.")
    file = await session.scalar(
        select(ImportedFile)
        .where(
            ImportedFile.id == file_id,
            ImportedFile.import_job_id == job_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if file is None:
        raise NotFoundError("ImportedFile", file_id)
    details = file.diagnostics.get("comicinfo_enrichment", {})
    if not isinstance(details, dict) or file.status is not ImportedFileStatus.IMPORTED:
        raise ValidationError("This file has no imported metadata work to retry.")
    if details.get("status") in {"pending", "complete"}:
        return False
    if details.get("status") != "failed":
        raise ValidationError("This file has no failed metadata write to retry.")
    if (
        details.get("requires_paired_writer")
        and not get_settings().metadata_paired_import_writer_enabled
    ):
        raise ValidationError(
            "Open the issue to review and write both metadata documents. "
            "A ComicInfo-only retry cannot resolve this conflict."
        )
    library = (
        await session.get(
            LibraryFile, file.library_file_id, with_for_update=True, populate_existing=True
        )
        if file.library_file_id is not None
        else None
    )
    if problem := await asyncio.to_thread(_retry_problem, file, library):
        raise ValidationError(problem)
    active = await session.scalar(
        select(ArchiveMetadataPublication.id)
        .where(
            ArchiveMetadataPublication.active_file_id == file.library_file_id,
            ArchiveMetadataPublication.active_path_key.is_not(None),
        )
        .limit(1)
    )
    if active is not None:
        raise ValidationError(
            "An archive write still needs recovery. Retry after recovery completes."
        )
    file.diagnostics = {
        **file.diagnostics,
        "comicinfo_enrichment": {
            **details,
            "status": "pending",
            "retry_requested_at": datetime.now(UTC).isoformat(),
        },
    }
    session.add(
        ImportJobLog(
            import_job_id=job_id,
            level="INFO",
            event="import_archive_metadata_retry_requested",
            message=f"Archive metadata retry requested for {file.file_name}",
            data={"imported_file_id": file_id, "actor": actor},
        )
    )
    await session.flush()
    return True
