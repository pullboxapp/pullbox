"""Shared Import History filters, Follow-up eligibility and exact cleanup previews."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import ColumnElement, String, and_, case, cast, func, or_, select

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.exceptions import ValidationError
from pullbox.models.import_job import (
    ImportControlRequest,
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportFileHandlingMode,
    ImportJob,
    ImportJobAction,
    ImportJobActionStatus,
    ImportJobStatus,
    ImportSeriesStatus,
)
from pullbox.models.series import Series
from pullbox.models.story_arc import ImportedStoryArcStatus
from pullbox.models.story_arc_import import ImportedStoryArc
from pullbox.models.story_arc_sync import StoryArcSyncWork, StoryArcSyncWorkState
from pullbox.services.import_catalog_outcomes import MANUAL_CATALOG_OUTCOMES, catalog_outcome
from pullbox.services.import_job_archive import ARCHIVABLE_STATUSES
from pullbox.services.import_metadata_follow_up import failed_metadata_write_filter

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

FOLLOW_UP_JOB_STATUSES = (ImportJobStatus.COMPLETED, ImportJobStatus.FAILED)
FOLLOW_UP_SERIES_STATUSES = (
    ImportSeriesStatus.NO_MATCH,
    ImportSeriesStatus.RECOVERY_PENDING,
    ImportSeriesStatus.FAILED,
)
FOLLOW_UP_FILE_STATUSES = (
    ImportedFileStatus.NO_MATCH,
    ImportedFileStatus.FAILED,
    ImportedFileStatus.SAFETY_BLOCKED,
    ImportedFileStatus.CONFLICT,
)
_VERIFIED_CROSS_FOLDER_METHODS = (
    "verified_cross_folder_issue_identity",
    "verified_cross_folder_series_issue_filename",
)


def pending_issue_choice() -> ColumnElement[bool]:
    """Only a separately staged Follow-up choice, not ordinary unselected matches."""
    return and_(
        ImportedFile.status == ImportedFileStatus.MATCHED,
        ImportedFile.include_in_import.is_(False),
        # Deleting the target clears its FK, not the outstanding recovery decision.
        ImportedFile.library_file_id.is_(None),
        ImportedFile.diagnostics["follow_up_issue_choice"].as_boolean().is_(True),
    )


def misplaced_file_filter() -> ColumnElement[bool]:
    misplaced = ImportedFile.diagnostics["mylar3_cross_folder_reconciliation"]
    cleanup = ImportedFile.diagnostics["misplaced_source_cleanup"]
    return and_(
        misplaced["method"].as_string().in_(_VERIFIED_CROSS_FOLDER_METHODS),
        or_(
            and_(
                ImportedFile.status == ImportedFileStatus.IMPORTED,
                misplaced["role"].as_string() == "canonical",
                misplaced["restored_at"].as_string().is_(None),
                ImportedFile.library_file_id.is_not(None),
            ),
            and_(
                ImportedFile.status == ImportedFileStatus.DUPLICATE_FILE,
                misplaced["role"].as_string() == "identical_duplicate",
                cleanup["action"].as_string().is_(None),
                ImportedFile.duplicate_of_file_id.is_not(None),
                ImportedFile.content_hash.is_not(None),
            ),
        ),
    )


def follow_up_job_filter() -> ColumnElement[bool]:
    unresolved_series = (
        select(ImportedSeries.id)
        .where(
            ImportedSeries.import_job_id == ImportJob.id,
            ImportedSeries.status.in_(FOLLOW_UP_SERIES_STATUSES),
        )
        .exists()
    )
    unresolved_files = (
        select(ImportedFile.id)
        .where(
            ImportedFile.import_job_id == ImportJob.id,
            or_(ImportedFile.status.in_(FOLLOW_UP_FILE_STATUSES), pending_issue_choice()),
        )
        .exists()
    )
    misplaced_files = (
        select(ImportedFile.id)
        .where(ImportedFile.import_job_id == ImportJob.id, misplaced_file_filter())
        .exists()
    )
    unresolved_story_arcs = (
        select(ImportedStoryArc.id)
        .where(
            ImportedStoryArc.import_job_id == ImportJob.id,
            ImportedStoryArc.materialized_story_arc_id.is_(None),
            ImportedStoryArc.status != ImportedStoryArcStatus.SKIPPED,
        )
        .exists()
    )
    manual_catalog = (
        select(ImportedSeries.id)
        .join(Series, Series.id == ImportedSeries.series_id)
        .where(
            ImportedSeries.import_job_id == ImportJob.id,
            ImportedSeries.status == ImportSeriesStatus.IMPORTED,
            catalog_outcome().in_(MANUAL_CATALOG_OUTCOMES),
        )
        .exists()
    )
    return or_(
        unresolved_series,
        unresolved_files,
        misplaced_files,
        unresolved_story_arcs,
        manual_catalog,
        select(ImportedFile.id)
        .where(
            ImportedFile.import_job_id == ImportJob.id,
            failed_metadata_write_filter(),
        )
        .exists(),
    )


def history_filters(
    *,
    search: str = "",
    status: str = "",
    handling: str = "",
    archived: bool = False,
    include_private: bool = True,
) -> list[ColumnElement[bool]]:
    """Match a job only once, even if many of its original rows match."""
    filters: list[ColumnElement[bool]] = [
        ImportJob.archived_at.is_not(None) if archived else ImportJob.archived_at.is_(None)
    ]
    if status == "follow_up":
        filters.extend([ImportJob.status.in_(FOLLOW_UP_JOB_STATUSES), follow_up_job_filter()])
    elif status:
        filters.append(ImportJob.status == ImportJobStatus(status))
    if handling:
        filters.append(ImportJob.file_handling_mode == ImportFileHandlingMode(handling))
    term = search.strip()
    if not term:
        return filters
    job_id = re.fullmatch(r"(?:import\s*)?#(\d{1,18})", term, re.I)
    if job_id:
        filters.append(cast(ImportJob.id, String) == str(int(job_id[1])))
        return filters

    conditions = [
        cast(ImportJob.status, String).icontains(term.replace(" ", "_"), autoescape=True),
        cast(ImportJob.source_type, String).icontains(term, autoescape=True),
        select(ImportedSeries.id)
        .where(
            ImportedSeries.import_job_id == ImportJob.id,
            or_(
                ImportedSeries.raw_series_name.icontains(term, autoescape=True),
                ImportedSeries.cv_title.icontains(term, autoescape=True),
            ),
        )
        .exists(),
        select(ImportedFile.id)
        .where(
            ImportedFile.import_job_id == ImportJob.id,
            ImportedFile.file_name.icontains(term, autoescape=True),
        )
        .exists(),
    ]
    if include_private:
        conditions.extend(
            [
                ImportJob.source_path.icontains(term, autoescape=True),
                ImportJob.error_message.icontains(term, autoescape=True),
            ]
        )
    if re.fullmatch(r"\d{1,18}", term):
        conditions.append(cast(ImportJob.id, String) == str(int(term)))
    filters.append(or_(*conditions))
    return filters


@dataclass(frozen=True)
class HistoryScope:
    total: int
    archive_ids: tuple[int, ...]
    clear_ids: tuple[int, ...]
    revision: str


def archive_eligible_filter() -> ColumnElement[bool]:
    """Never hide pending work, unresolved reviews or incomplete rollbacks."""
    pending_writes = (
        select(ImportedFile.id)
        .where(
            ImportedFile.import_job_id == ImportJob.id,
            ImportedFile.status == ImportedFileStatus.IMPORTED,
            ImportedFile.diagnostics["comicinfo_enrichment"]["status"].as_string() == "pending",
        )
        .exists()
    )
    pending_catalog = (
        select(ImportedSeries.id)
        .join(Series, Series.id == ImportedSeries.series_id)
        .where(
            ImportedSeries.import_job_id == ImportJob.id,
            ImportedSeries.status == ImportSeriesStatus.IMPORTED,
            catalog_outcome().in_(("pending", "retry")),
        )
        .exists()
    )
    pending_arcs = (
        select(StoryArcSyncWork.id)
        .where(
            StoryArcSyncWork.origin_import_job_id == ImportJob.id,
            StoryArcSyncWork.state.not_in(
                [StoryArcSyncWorkState.CANCELLED, StoryArcSyncWorkState.COMPLETED]
            ),
        )
        .exists()
    )
    failed_rollback = (
        select(ImportJobAction.id)
        .where(
            ImportJobAction.import_job_id == ImportJob.id,
            ImportJobAction.status == ImportJobActionStatus.ROLLBACK_FAILED,
        )
        .exists()
    )
    # Cancelled scans can contain unmatched candidates, not active Follow-up.
    needs_review = case(
        (ImportJob.status.in_(FOLLOW_UP_JOB_STATUSES), follow_up_job_filter()), else_=False
    )
    return and_(
        ImportJob.status.in_(ARCHIVABLE_STATUSES),
        ImportJob.control_request == ImportControlRequest.NONE,
        ~needs_review,
        ~pending_writes,
        ~pending_catalog,
        ~pending_arcs,
        ~failed_rollback,
        func.coalesce(ImportJob.progress_snapshot["phase"].as_string(), "")
        != "rollback_incomplete",
    )


async def history_cleanup_scope(
    session: AsyncSession,
    *,
    search: str = "",
    status: str = "",
    handling: str = "",
    lock: bool = False,
) -> HistoryScope:
    """Skip open work. Permanent cleanup is limited to jobs with no recoverable imports."""
    can_archive = archive_eligible_filter()
    keep_evidence = or_(
        select(ImportJobAction.id).where(ImportJobAction.import_job_id == ImportJob.id).exists(),
        select(StoryArcSyncWork.id)
        .where(StoryArcSyncWork.origin_import_job_id == ImportJob.id)
        .exists(),
        select(ImportedFile.id)
        .where(
            ImportedFile.import_job_id == ImportJob.id,
            ImportedFile.status == ImportedFileStatus.IMPORTED,
        )
        .exists(),
        select(ImportedSeries.id)
        .where(
            ImportedSeries.import_job_id == ImportJob.id,
            ImportedSeries.status == ImportSeriesStatus.IMPORTED,
        )
        .exists(),
        select(ImportedStoryArc.id)
        .where(
            ImportedStoryArc.import_job_id == ImportJob.id,
            ImportedStoryArc.materialized_story_arc_id.is_not(None),
        )
        .exists(),
    )
    statement = (
        select(
            ImportJob.id,
            ImportJob.status,
            ImportJob.created_at,
            ImportJob.updated_at,
            can_archive,
            keep_evidence,
        )
        .where(*history_filters(search=search, status=status, handling=handling))
        .order_by(ImportJob.id)
    )
    if lock:
        statement = statement.with_for_update(of=ImportJob)
    rows = (await session.execute(statement)).all()
    digest = hashlib.sha256()
    archive, clear = [], []
    for job_id, state, created, updated, eligible, protected in rows:
        digest.update(
            f"{job_id}:{state.value}:{created}:{updated}:{eligible}:{protected};".encode()
        )
        if eligible:
            archive.append(job_id)
            if not protected:
                clear.append(job_id)
    return HistoryScope(len(rows), tuple(archive), tuple(clear), digest.hexdigest())


def history_confirmation(
    scope: HistoryScope,
    actor_id: int,
    *,
    search: str,
    status: str,
    handling: str,
    token: str | None = None,
) -> str:
    """Issue or verify a ten-minute preview bound to this operator, filter and job set."""
    signer = URLSafeTimedSerializer(get_application_secret(), salt="import-history-cleanup-v1")
    payload = [actor_id, search, status, handling, scope.revision]
    if token is None:
        return str(signer.dumps(payload))
    try:
        if signer.loads(token, max_age=600) == payload:
            return token
    except BadData:
        pass
    raise ValidationError(
        "Import history changed or the preview expired. Review the selection again."
    )
