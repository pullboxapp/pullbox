"""Completed-download post-processing queue drain."""

from __future__ import annotations

import asyncio
import secrets
import time as _time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import structlog
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.database import get_session_factory
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.services.post_processing_metadata_review import DOWNLOAD_METADATA_CONFLICT
from pullbox.services.post_processing_operation_progress import (
    project_post_processing_operation_progress,
)
from pullbox.services.post_processing_recovery import (
    finish_file_review,
    lock_claim,
    matches_registration,
    record_processing_event,
    registration,
    require_claim,
)
from pullbox.services.story_arc_sync_queue import request_story_arc_sync_now
from pullbox.tasks.download_lifecycle import classify_post_processing_error
from pullbox.tasks.post_processing_progress import (
    PostProcessingPhase,
    _clear_post_processing,
    _mark_post_processing_complete,
    _set_post_processing_phase,
    get_all_post_processing_progress,
)

if TYPE_CHECKING:
    from sqlalchemy.engine import CursorResult

logger = structlog.get_logger(__name__)

RunPostProcessing = Callable[[AsyncSession, DownloadHistory], Awaitable[None]]
_process_completed_lock = asyncio.Lock()
_POST_PROCESSING_CLAIM_LEASE = timedelta(minutes=15)


async def _file_review(
    session: AsyncSession,
    download: DownloadHistory,
    reason: str,
    *,
    failure_class: str,
    library_file_id: int | None,
) -> None:
    """A retained job is actionable in Recovery, never as a new search result."""
    key = f"pullbox-file://download/{download.id}"
    identity = (PendingMatch.issue_id == download.issue_id, PendingMatch.download_url == key)
    review = await session.scalar(select(PendingMatch).where(*identity))
    if review is None:
        review = PendingMatch(
            issue_id=download.issue_id,
            download_url=key,
            release_title=download.title,
            indexer_id=download.indexer_id,
            is_torrent=download.download_client.is_torrent,
            file_size=download.file_size,
            confidence="low",
        )
        session.add(review)
    review.match_details = {
        "source_kind": "client_file",
        "failure_class": failure_class,
        "library_file_id": library_file_id,
        "provider_name": download.download_client.value,
        "download_id": download.id,
        "review_reason": reason,
    }
    record_processing_event(download, failure_class)
    review.status = PendingMatchStatus.PENDING
    review.resolved_at = None
    review.resolved_by = None


async def _record_failure(
    session: AsyncSession, dl: DownloadHistory, exc: Exception
) -> tuple[str, int | None]:
    failure = classify_post_processing_error(exc)
    file = await session.scalar(select(LibraryFile).where(LibraryFile.issue_id == dl.issue_id))
    owned = file is not None and matches_registration(dl, file) and dl.final_path == file.file_path
    issue = await session.get(Issue, dl.issue_id)
    if issue and issue.status == IssueStatus.DOWNLOADING:
        issue.status = IssueStatus.OWNED if file is not None else IssueStatus.WANTED
    if dl.final_path or registration(dl):
        if not owned:
            failure = "file_registration"
        elif not str(dl.final_path).casefold().endswith(".cbz"):
            failure = "file_conversion"
        else:
            failure = "file_metadata"
    elif failure in {"source_visibility", "source_unreadable", "path_not_found"}:
        failure = "file_discovery"
    elif failure == "bad_release":
        failure = "file_safety"
    elif failure not in {"file_discovery", "file_identity", "file_safety"}:
        failure = "file_processing"
    owned_file_id = file.id if owned and file else None
    if dl.download_client != DownloadClientType.DIRECT and dl.downloaded_path:
        await _file_review(
            session,
            dl,
            dl.error_message or "Post-processing failed",
            failure_class=failure,
            library_file_id=owned_file_id,
        )
    return failure, owned_file_id


async def _claim_completed_download(
    session: AsyncSession,
    download_id: int,
    *,
    now: datetime,
) -> str | None:
    """Atomically lease one completed row before any post-processing I/O."""
    token = secrets.token_urlsafe(24)
    stale_before = now - _POST_PROCESSING_CLAIM_LEASE
    result = cast(
        "CursorResult[Any]",
        await session.execute(
            update(DownloadHistory)
            .where(
                DownloadHistory.id == download_id,
                DownloadHistory.state == DownloadState.COMPLETED,
                DownloadHistory.imported_at.is_(None),
                or_(
                    DownloadHistory.post_processing_claim_token.is_(None),
                    DownloadHistory.post_processing_claimed_at.is_(None),
                    DownloadHistory.post_processing_claimed_at <= stale_before,
                ),
            )
            .values(
                post_processing_claim_token=token,
                post_processing_claimed_at=now,
            )
        ),
    )
    await session.commit()
    return token if result.rowcount == 1 else None


async def process_completed(
    run_post_processing: RunPostProcessing,
    *,
    session_factory: Any | None = None,
    event_logger: Any | None = None,
) -> None:
    """Post-process downloads that completed but have not yet been imported."""
    log = event_logger or logger
    if _process_completed_lock.locked():
        log.debug("process_completed_skipped_locked")
        return

    await _process_completed_lock.acquire()
    try:
        factory = session_factory or get_session_factory()

        start: float | None = None
        queued_total = 0
        processed = 0
        failed = 0

        while True:
            # Drain the queue until no completed, unimported items remain.
            download_ids: list[int] = []
            async with factory() as session:
                try:
                    result = await session.execute(
                        select(DownloadHistory.id).where(
                            DownloadHistory.state == DownloadState.COMPLETED,
                            DownloadHistory.imported_at.is_(None),
                            or_(
                                DownloadHistory.post_processing_claim_token.is_(None),
                                DownloadHistory.post_processing_claimed_at.is_(None),
                                DownloadHistory.post_processing_claimed_at
                                <= datetime.now(UTC) - _POST_PROCESSING_CLAIM_LEASE,
                            ),
                        )
                    )
                    download_ids = [row[0] for row in result.all()]
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise

            if not download_ids:
                if start is None:
                    return
                break

            if start is None:
                start = _time.monotonic()
                log.info("process_completed_start", count=len(download_ids))
            else:
                log.debug("process_completed_drain_batch", count=len(download_ids))

            queued_total += len(download_ids)

            # Process each download in its own session so file I/O does not
            # hold long SQLite write locks.
            for dl_id in download_ids:
                completed_age_ms: float | None = None
                handoff_start: float | None = None
                claim_token = None
                async with factory(autoflush=False) as session:
                    try:
                        claim_token = await _claim_completed_download(
                            session,
                            dl_id,
                            now=datetime.now(UTC),
                        )
                        if claim_token is None:
                            continue
                        download = await session.get(DownloadHistory, dl_id)
                        if (
                            not download
                            or download.state != DownloadState.COMPLETED
                            or download.imported_at is not None
                        ):
                            continue

                        completed_age_ms = (
                            max(
                                0.0,
                                (datetime.now(UTC) - download.completed_at).total_seconds() * 1000,
                            )
                            if download.completed_at is not None
                            else None
                        )
                        handoff_start = _time.monotonic()
                        issue_id, client = download.issue_id, download.download_client.value
                        log.info(
                            "post_processing_handoff_started",
                            download_id=dl_id,
                            issue_id=issue_id,
                            download_client=client,
                            completed_age_ms=round(completed_age_ms, 1)
                            if completed_age_ms is not None
                            else None,
                        )
                        _set_post_processing_phase(dl_id, PostProcessingPhase.RESOLVING_SOURCE)
                        await run_post_processing(session, download)

                        await require_claim(session, dl_id, claim_token)
                        # State stays at COMPLETED; imported_at marks success.
                        download.imported_at = datetime.now(UTC)
                        if download.error_message:
                            await finish_file_review(session, download)
                        download.error_message = None
                        download.post_processing_size_approval = None
                        download.post_processing_claim_token = None
                        download.post_processing_claimed_at = None
                        complete = PostProcessingPhase.IMPORT_COMPLETE
                        await project_post_processing_operation_progress(
                            session,
                            download,
                            SimpleNamespace(phase=complete, phase_label=complete.label),
                        )
                        await session.commit()
                        _mark_post_processing_complete(dl_id)
                        processed += 1
                        log.info(
                            "post_processing_handoff_complete",
                            download_id=dl_id,
                            issue_id=issue_id,
                            download_client=client,
                            completed_age_ms=round(completed_age_ms, 1)
                            if completed_age_ms is not None
                            else None,
                            post_processing_duration_ms=round(
                                (_time.monotonic() - handoff_start) * 1000,
                                1,
                            ),
                        )

                        try:
                            from pullbox.services.direct_metadata_recovery import (
                                reconcile_metadata_replacements,
                            )

                            await reconcile_metadata_replacements(session, issue_id)
                        except Exception:
                            # Recovery follow-up must not fail an already committed import.
                            log.warning(
                                "partial_issue_replacement_reconciliation_failed_after_completion",
                                download_id=dl_id,
                                exc_info=True,
                            )
                        try:
                            request_story_arc_sync_now()
                        except Exception:
                            # Canonical completion is already durable. This
                            # latency-only nudge must never enter failure repair.
                            log.warning(
                                "story_arc_sync_trigger_failed_after_completion",
                                download_id=dl_id,
                                exc_info=True,
                            )
                    except Exception as exc:
                        failed_duration_ms = (
                            round((_time.monotonic() - handoff_start) * 1000, 1)
                            if handoff_start is not None
                            else None
                        )
                        snapshot = get_all_post_processing_progress().get(dl_id)
                        _clear_post_processing(dl_id)
                        await session.rollback()
                        failed += 1
                        # Mark failed in a fresh mini-session so the error is persisted.
                        async with factory() as err_session:
                            try:
                                if not claim_token:
                                    log.exception("post_processing_claim_failed", download_id=dl_id)
                                    raise
                                dl = await lock_claim(err_session, dl_id, claim_token)
                                if dl is None:
                                    log.warning("post_processing_claim_lost", download_id=dl_id)
                                    continue
                                dl.state = DownloadState.FAILED
                                dl.error_message = str(exc) or "Post-processing failed"
                                if "metadata_review" in (
                                    dl.post_processing_size_approval or {}
                                ) and not dl.error_message.startswith(DOWNLOAD_METADATA_CONFLICT):
                                    dl.error_message = (
                                        f"{DOWNLOAD_METADATA_CONFLICT} {dl.error_message}"
                                    )
                                dl.post_processing_size_approval = None
                                dl.post_processing_claim_token = None
                                dl.post_processing_claimed_at = None

                                category, library_file_id = await _record_failure(
                                    err_session, dl, exc
                                )
                                issue_id, client = dl.issue_id, dl.download_client.value
                                await project_post_processing_operation_progress(
                                    err_session,
                                    dl,
                                )

                                await err_session.commit()
                            except Exception:
                                await err_session.rollback()
                                log.exception("post_processing_recovery_failed", download_id=dl_id)
                                raise

                        log.info(
                            "post_processing_handoff_failed",
                            download_id=dl_id,
                            issue_id=issue_id,
                            download_client=client,
                            failure_class=category,
                            phase=snapshot.phase.value if snapshot else "unknown",
                            library_file_id=library_file_id,
                            error_type=type(exc).__name__,
                            completed_age_ms=round(completed_age_ms, 1)
                            if completed_age_ms is not None
                            else None,
                            post_processing_duration_ms=failed_duration_ms,
                        )
                        log.exception(
                            "process_completed_failed",
                            download_id=dl_id,
                        )

        duration_ms = (_time.monotonic() - start) * 1000
        log.info(
            "process_completed_done",
            processed=processed,
            failed=failed,
            total=queued_total,
            duration_ms=round(duration_ms, 1),
        )
    finally:
        _process_completed_lock.release()
