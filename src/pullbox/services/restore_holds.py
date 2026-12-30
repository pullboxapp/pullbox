"""Quarantine work captured in a SQLite restore point before starting any workers."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import lazyload, selectinload

from pullbox.models.airdcpp import AirDcppAcquisition
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication, PublicationState
from pullbox.models.config import SystemConfig
from pullbox.models.direct_acquisition import (
    DirectAcquisitionAttempt,
    DirectAcquisitionState,
    DirectArtifactState,
)
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.import_job import (
    ImportControlRequest,
    ImportedFile,
    ImportedFileStatus,
    ImportJob,
    ImportJobStatus,
)
from pullbox.models.library_conversion import LibraryConversion
from pullbox.models.library_removal import LibraryRemoval
from pullbox.models.metadata_series_retry import RESTORED_RETRY, MetadataSeriesRetry
from pullbox.models.operation_progress import OperationProgress, OperationProgressState
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.models.series import IssueCatalogState, Series
from pullbox.models.story_arc_sync import StoryArcSyncWork, StoryArcSyncWorkState
from pullbox.services.direct_acquisition_recovery import _RUNNABLE_STATES
from pullbox.services.import_catalog_outcomes import retryable_catalog_error_filter
from pullbox.services.submission_guard import is_submission_hold, recoverable_filesystem_failure
from pullbox.services.wanted_search_sweep import load_wanted_search_sweep, save_wanted_search_sweep
from pullbox.tasks.metadata_sweep_state import TASK_IDS, load_sweep, save_sweep
from pullbox.utilities.models import JobState, UtilityJob

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from sqlalchemy.sql.dml import Update

CHECKPOINT = "backup_restore_work_checkpoint"
_REVIEW = "Held after database restore. Check the current files and client state before continuing."


async def _count(db: AsyncSession, statement: Update) -> int:
    result = await db.execute(statement.execution_options(synchronize_session=False))
    if not isinstance(result, CursorResult) or result.rowcount < 0:
        raise RuntimeError("Unable to verify the restored work hold")
    return result.rowcount


async def _hold_downloads(db: AsyncSession) -> int:
    count = 0
    rows = await db.scalars(
        select(DownloadHistory)
        .options(lazyload("*"))
        .where(
            DownloadHistory.imported_at.is_(None),
            or_(
                DownloadHistory.state.not_in((DownloadState.FAILED, DownloadState.IMPORTED)),
                recoverable_filesystem_failure(),
                (DownloadHistory.state == DownloadState.FAILED)
                & select(AirDcppAcquisition.id)
                .where(
                    AirDcppAcquisition.download_history_id == DownloadHistory.id,
                    AirDcppAcquisition.client_state.in_(
                        ("download_error", "completion_validation_error", "source_search_pending")
                    ),
                )
                .exists(),
            ),
        )
    )
    for row in rows:
        if is_submission_hold(row):
            # Keep the original reservation and its identity proof usable for manual checks.
            if row.submission_hold is not None:
                row.submission_hold = {**row.submission_hold, "manual": True}
            else:
                reviews = await db.scalars(
                    select(PendingMatch).where(
                        PendingMatch.status == PendingMatchStatus.PENDING,
                        PendingMatch.match_details["submission_hold"]["download_id"].as_integer()
                        == row.id,
                    )
                )
                for review in reviews:
                    review.match_details = {
                        **review.match_details,
                        "submission_hold": {
                            **review.match_details["submission_hold"],
                            "manual": True,
                        },
                    }
        else:
            row.submission_hold = {**(row.submission_hold or {}), "restore_hold": True}
            if row.state != DownloadState.FAILED:
                row.state = DownloadState.PAUSED
                row.error_message = _REVIEW
        row.post_processing_claim_token = None
        row.post_processing_claimed_at = None
        count += 1
    return count


async def _hold_direct(db: AsyncSession) -> int:
    attempts = await db.scalars(
        select(DirectAcquisitionAttempt)
        .options(selectinload(DirectAcquisitionAttempt.artifact_attempts))
        .where(
            DirectAcquisitionAttempt.state.in_(
                (*_RUNNABLE_STATES, DirectAcquisitionState.RETRY_PENDING)
            )
        )
    )
    count = 0
    for attempt in attempts:
        count += 1
        attempt.state = DirectAcquisitionState.PAUSED
        attempt.error_message = _REVIEW
        for artifact in attempt.artifact_attempts:
            if artifact.is_selected and artifact.state in {
                DirectArtifactState.PLANNED,
                DirectArtifactState.RESOLVING,
                DirectArtifactState.TRANSFERRING,
                DirectArtifactState.VALIDATING,
                DirectArtifactState.RETRY_PENDING,
            }:
                artifact.state = DirectArtifactState.PAUSED
    return count


async def _hold_imports(db: AsyncSession) -> int:
    count = 0
    jobs = await db.scalars(
        select(ImportJob)
        .options(lazyload("*"))
        .where(
            or_(
                ImportJob.status.in_(
                    (
                        ImportJobStatus.PENDING,
                        ImportJobStatus.SCANNING,
                        ImportJobStatus.PAUSING,
                        ImportJobStatus.ANALYZING,
                        ImportJobStatus.MATCHING,
                        ImportJobStatus.FILE_MATCHING,
                        ImportJobStatus.IMPORTING,
                        ImportJobStatus.CANCELLING,
                        ImportJobStatus.ROLLING_BACK,
                    )
                ),
                (ImportJob.status == ImportJobStatus.PAUSED)
                & (ImportJob.progress_snapshot["pause_reason"].as_string() == "startup_recovery"),
            )
        )
    )
    for job in jobs:
        rollback = job.status in {ImportJobStatus.CANCELLING, ImportJobStatus.ROLLING_BACK}
        job.status = ImportJobStatus.STALLED if rollback else ImportJobStatus.PAUSED
        snapshot = dict(job.progress_snapshot or {})
        snapshot.pop("startup_recovery_dispatch_pending", None)
        job.progress_snapshot = {
            **snapshot,
            "pause_reason": "restored_backup",
            "message": _REVIEW,
            "status": job.status.value,
        }
        count += 1
    count += await _count(
        db,
        update(ImportJob)
        .where(ImportJob.story_arc_placement_followup_pending.is_(True))
        .values(story_arc_placement_followup_pending=False),
    )
    # Old scans can retain a "pending" diagnostic even for files that were
    # never imported. Match the worker's admission rules, not the label alone.
    review = (
        ImportedFile.diagnostics["review_source_action"]["state"]
        .as_string()
        .in_(("pending", "matching"))
    )
    enrichment = (
        (ImportedFile.status == ImportedFileStatus.IMPORTED)
        & (ImportJob.status == ImportJobStatus.COMPLETED)
        & (ImportJob.control_request == ImportControlRequest.NONE)
        & (ImportedFile.diagnostics["comicinfo_enrichment"]["status"].as_string() == "pending")
    )
    pending = await db.execute(
        select(ImportedFile, review, enrichment)
        .join(ImportJob, ImportedFile.import_job_id == ImportJob.id)
        .options(lazyload("*"))
        .where(review | enrichment)
    )
    for file, can_review, can_enrich in pending:
        details = dict(file.diagnostics)
        if can_review:
            details["review_source_action"] = {
                **details["review_source_action"],
                "state": "failed",
                "message": _REVIEW,
            }
        if can_enrich:
            details["comicinfo_enrichment"] = {
                **details["comicinfo_enrichment"],
                "status": "failed",
                "message": _REVIEW,
            }
        file.diagnostics = details
        count += 1
    return count + await _count(
        db,
        update(Series)
        .where(
            or_(
                Series.issue_catalog_state == IssueCatalogState.HYDRATING,
                (Series.issue_catalog_state == IssueCatalogState.FAILED)
                & retryable_catalog_error_filter(),
            )
        )
        .values(issue_catalog_state=IssueCatalogState.FAILED, issue_catalog_error=_REVIEW),
    )


async def _hold_continuations(db: AsyncSession) -> int:
    count = await _count(
        db,
        update(MetadataSeriesRetry)
        .where(MetadataSeriesRetry.config_key != RESTORED_RETRY)
        .values(config_key=RESTORED_RETRY, revision=MetadataSeriesRetry.revision + 1),
    )
    for task_id in TASK_IDS:
        state = await load_sweep(db, task_id)
        if state.active:
            await save_sweep(
                db, task_id, replace(state, active=False, retry_at=0, held=True, wait_reason="")
            )
            count += 1
    sweep = await load_wanted_search_sweep(db)
    if sweep and sweep.state in {"running", "waiting"}:
        await save_wanted_search_sweep(
            db, replace(sweep, state="failed", next_batch_at=None, message=_REVIEW)
        )
        count += 1
    for row in await db.scalars(
        select(Entry).where(
            Entry.request["active"].as_boolean().is_(True),
            or_(
                (Entry.provider_name == "library")
                & (Entry.cache_kind == "series-provider-sync-v1"),
                (Entry.provider_name == "artwork") & (Entry.cache_kind == "library-artwork-v1"),
            ),
        )
    ):
        row.request = {**row.request, "active": False}
        if row.provider_name == "library":
            row.payload = {
                **row.payload,
                "progress": {**row.payload.get("progress", {}), "paused": True},
            }
        else:
            row.payload = {**row.payload, "paused": True}
        count += 1
    return count


async def _hold_file_work(db: AsyncSession) -> int:
    # Reservations stay in place. Recovery must not finalize or undo historical file operations.
    count = await _count(
        db,
        update(ArchiveMetadataPublication)
        .where(
            ArchiveMetadataPublication.state.in_(
                (PublicationState.INTENDED, PublicationState.PUBLISHED)
            )
        )
        .values(state=PublicationState.REVIEW),
    )
    for model in (LibraryConversion, LibraryRemoval):
        count += await _count(
            db,
            update(model)
            .where(model.active.is_(True), model.state != "review")
            .values(state="review"),
        )
    return count + await _count(
        db,
        update(StoryArcSyncWork)
        .where(
            StoryArcSyncWork.state.in_(
                (
                    StoryArcSyncWorkState.QUEUED,
                    StoryArcSyncWorkState.RUNNING,
                    StoryArcSyncWorkState.RETRY_WAIT,
                )
            )
        )
        .values(
            state=StoryArcSyncWorkState.FAILED,
            claim_token=None,
            claimed_at=None,
            next_attempt_at=None,
            last_error_code="restore_review",
            last_error_detail=_REVIEW,
        ),
    )


@dataclass(frozen=True, slots=True)
class RestoreHold:
    counts: dict[str, int]
    already_applied: bool


async def hold_restored_work(factory: async_sessionmaker[AsyncSession], token: str) -> RestoreHold:
    # Commit the receipt with the holds, not with the slower file scan. If interrupted,
    # repeating the scan must not quarantine jobs created since the restore.
    async with factory.begin() as db:
        receipt = await db.get(SystemConfig, CHECKPOINT)
        if receipt:
            saved = json.loads(receipt.value)
            if saved["token"] == token:
                return RestoreHold(dict(saved["held"]), already_applied=True)
        now = datetime.now(UTC).isoformat()
        utilities = await _count(
            db,
            update(UtilityJob)
            .where(UtilityJob.state.in_((JobState.RUNNING, JobState.QUEUED, JobState.PAUSING)))
            .values(
                state=JobState.PAUSED, paused_at=now, queue_position=None, error_message=_REVIEW
            ),
        )
        utilities += await _count(
            db,
            update(UtilityJob)
            .where(UtilityJob.state.in_((JobState.CANCELLING, JobState.ROLLING_BACK)))
            .values(
                state=JobState.FAILED, completed_at=now, queue_position=None, error_message=_REVIEW
            ),
        )
        held = {
            "utilities": utilities,
            "direct": await _hold_direct(db),
            "downloads": await _hold_downloads(db),
            "imports": await _hold_imports(db),
            "continuations": await _hold_continuations(db),
            "file_jobs": await _hold_file_work(db),
        }
        await db.execute(
            update(OperationProgress)
            .where(
                OperationProgress.state.in_(
                    (
                        OperationProgressState.QUEUED,
                        OperationProgressState.RUNNING,
                        OperationProgressState.RETRYING,
                    )
                )
            )
            .values(state=OperationProgressState.PAUSED, attention_required=True, message=_REVIEW)
        )
        if not receipt:
            receipt = SystemConfig(key=CHECKPOINT)
            db.add(receipt)
        receipt.value = json.dumps({"token": token, "held": held, "at": now})
        return RestoreHold(held, already_applied=False)
