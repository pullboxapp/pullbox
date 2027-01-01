"""Bind client recovery to one retained registration, not merely a matching pathname."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import String, and_, cast, func, literal, or_, select, update

from pullbox.core.exceptions import ValidationError
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.library import LibraryFileStorageMode
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.services.issue_acquisition import intervention_lane_clause

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models import LibraryFile

_ORIGIN = "download_registration"


def remember_registration(download: DownloadHistory, file: LibraryFile) -> None:
    """The registration and both halves of its receipt commit together."""
    if not file.id or file.issue_id != download.issue_id:
        raise ValidationError("The download's library registration changed.")
    receipt = {
        "download_id": str(download.id),
        "issue_id": str(download.issue_id),
        "file_id": str(file.id),
        "registration": uuid4().hex,
    }
    file.naming_snapshot = {**(file.naming_snapshot or {}), _ORIGIN: receipt}
    download.recovery_history = [
        *(download.recovery_history or []),
        {"action": _ORIGIN, "at": datetime.now(UTC).isoformat(), **receipt},
    ]


def registration(download: DownloadHistory) -> dict[str, str] | None:
    return next(
        (
            entry
            for entry in reversed(download.recovery_history or [])
            if isinstance(entry, dict) and entry.get("action") == _ORIGIN
        ),
        None,
    )


def matches_registration(download: DownloadHistory, file: LibraryFile) -> bool:
    entry = registration(download)
    receipt = (file.naming_snapshot or {}).get(_ORIGIN)
    if entry is None:
        # Older downloads have only an exact registered path. Never follow a rename by issue ID.
        return (
            receipt is None
            and file.issue_id == download.issue_id
            and file.file_path == download.final_path
        )
    return bool(
        isinstance(receipt, dict)
        and entry.get("registration")
        and entry.get("download_id") == str(download.id)
        and entry.get("issue_id") == str(download.issue_id) == str(file.issue_id)
        and entry.get("file_id") == str(file.id)
        and all(
            receipt.get(k) == entry[k]
            for k in ("registration", "download_id", "file_id", "issue_id")
        )
    )


def retry_candidate(download: DownloadHistory) -> bool:
    """Only an unclaimed, failed client handoff can retry against a retained copy."""
    return bool(
        download.state == DownloadState.FAILED
        and download.download_client != DownloadClientType.DIRECT
        and download.downloaded_path
        and download.imported_at is None
        and download.error_message != "Cancelled by user"
        and last_processing_reason(download) != "dismissed"
        and download.post_processing_claim_token is None
        and download.post_processing_claimed_at is None
    )


def registration_changed(download: DownloadHistory, file: LibraryFile | None) -> bool:
    """Detect loss or replacement of a managed copy, including legacy path reuse."""
    if not download.final_path:
        return registration(download) is not None
    if not file or file.storage_mode != LibraryFileStorageMode.MANAGED:
        return True
    return file.file_path != download.final_path or not matches_registration(download, file)


async def queue_retained_processing(session: AsyncSession, download: DownloadHistory) -> bool:
    """Move only the reviewed, still unclaimed failure back to the import queue."""
    queued = await session.scalar(
        update(DownloadHistory)
        .where(
            DownloadHistory.id == download.id,
            DownloadHistory.issue_id == download.issue_id,
            DownloadHistory.state == DownloadState.FAILED,
            DownloadHistory.downloaded_path == download.downloaded_path,
            DownloadHistory.final_path == download.final_path,
            DownloadHistory.error_message == download.error_message,
            DownloadHistory.imported_at.is_(None),
            DownloadHistory.post_processing_claimed_at.is_(None),
            DownloadHistory.post_processing_claim_token.is_(None),
            ~dismissed_recovery(session),
        )
        .values(state=DownloadState.COMPLETED, post_processing_size_approval=None)
        .returning(DownloadHistory.id)
    )
    return queued is not None


async def retry_target_changed(session: AsyncSession, download: DownloadHistory) -> bool:
    from pullbox.models.library import LibraryFile

    if not download.final_path:
        return registration(download) is not None
    file = await session.scalar(
        select(LibraryFile).where(LibraryFile.issue_id == download.issue_id)
    )
    return registration_changed(download, file)


async def lock_claim(session: AsyncSession, download_id: int, token: str) -> DownloadHistory | None:
    """Fence the DB handoff with a conditional write, including on SQLite."""
    return await session.scalar(
        update(DownloadHistory)
        .where(
            DownloadHistory.id == download_id,
            DownloadHistory.state == DownloadState.COMPLETED,
            DownloadHistory.imported_at.is_(None),
            DownloadHistory.post_processing_claim_token == token,
        )
        .values(post_processing_claimed_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
        .returning(DownloadHistory)
    )


async def require_claim(session: AsyncSession, download_id: int, token: str) -> None:
    if await lock_claim(session, download_id, token) is None:
        raise ValidationError("The post-processing claim changed.")


def pending_file_review() -> ColumnElement[bool]:
    """Do not discard the recovery target while its Intervention item is still open."""
    return (
        select(PendingMatch.id)
        .where(
            PendingMatch.issue_id == DownloadHistory.issue_id,
            PendingMatch.status == PendingMatchStatus.PENDING,
            or_(
                PendingMatch.download_url
                == literal("pullbox-file://download/") + cast(DownloadHistory.id, String),
                (PendingMatch.download_url == DownloadHistory.download_url)
                & PendingMatch.download_url.startswith("pullbox-direct://attempt/")
                & or_(
                    # Keep exact failure matches protected even without a source_kind.
                    PendingMatch.match_details["failure_class"].as_string().is_not(None),
                    intervention_lane_clause("recovery"),
                ),
            ),
        )
        .exists()
    )


def _last_event_field(session: AsyncSession, field: str) -> ColumnElement[str]:
    # Only the last decision counts. SQLite and PostgreSQL spell the last array index differently.
    history = DownloadHistory.recovery_history
    if session.get_bind().dialect.name == "sqlite":
        return func.coalesce(func.json_extract(history, f"$[#-1].{field}"), "")
    return func.coalesce(history[-1][field].as_string(), "")


def dismissed_recovery(session: AsyncSession) -> ColumnElement[bool]:
    return and_(
        _last_event_field(session, "reason") == "dismissed",
        _last_event_field(session, "action") == "post_processing",
    )


def retained_failure(session: AsyncSession) -> ColumnElement[bool]:
    """Protect saved copies and size approvals even when no Intervention row exists."""
    from pullbox.core.partial_issue import QUIET_METADATA_RECOVERY_MESSAGES
    from pullbox.services.direct_artifact_pack import PACK_FULFILLED_MESSAGE

    d = DownloadHistory
    return and_(
        d.state == DownloadState.FAILED,
        or_(
            d.final_path.is_not(None),
            d.post_processing_size_approval.is_not(None),
            func.coalesce(d.error_message, "").startswith(
                "File safety: Archive decompressed size ("
            ),
            _last_event_field(session, "reason").startswith("file_", autoescape=True),
        ),
        ~dismissed_recovery(session),
        or_(
            d.download_client != DownloadClientType.DIRECT,
            d.error_message.is_(None),
            d.error_message.not_in((PACK_FULFILLED_MESSAGE, *QUIET_METADATA_RECOVERY_MESSAGES)),
        ),
    )


def history_cleanup_allowed(session: AsyncSession) -> ColumnElement[bool]:
    """Recheck ownership in the DELETE itself, not just when rendering History."""
    d = DownloadHistory
    return and_(
        d.post_processing_claim_token.is_(None),
        d.post_processing_claimed_at.is_(None),
        d.submission_hold.is_(None),
        ~pending_file_review(),
        ~retained_failure(session),
    )


async def dismiss_recovery(
    session: AsyncSession, download_id: int, *, pending_id: int | None = None
) -> None:
    """Close this review without changing the file, the failure or release eligibility."""
    from pullbox.services.download_history_classification import post_processing_failure_clause
    from pullbox.services.download_publication_recovery import pending_download_publications
    from pullbox.services.post_processing_operation_progress import (
        project_post_processing_operation_progress,
    )

    d = DownloadHistory
    row = await session.scalar(
        update(d)
        .where(
            d.id == download_id,
            post_processing_failure_clause(),
            d.post_processing_claim_token.is_(None),
            d.post_processing_claimed_at.is_(None),
            d.imported_at.is_(None),
            d.submission_hold.is_(None),
            or_(retained_failure(session), pending_file_review()),
        )
        .values(updated_at=d.updated_at)
        .execution_options(synchronize_session=False, populate_existing=True)
        .returning(d)
    )
    if row is None or last_processing_reason(row) == "dismissed":
        raise ValueError("Recovery changed. Refresh History before dismissing it.")
    if await pending_download_publications(session, [row]):
        raise ValueError("Finish recovery to verify the saved copy before dismissing it.")
    if row.download_client == DownloadClientType.DIRECT:
        if pending_id is not None:
            from pullbox.services.download_history_classification import (
                pending_direct_metadata_reviews,
            )

            reviews = await pending_direct_metadata_reviews(session, [row])
            if reviews.get(download_id) != pending_id:
                raise ValueError("This recovery no longer matches the download.")
        elif await session.scalar(select(d.id).where(d.id == download_id, pending_file_review())):
            raise ValueError("Dismiss this direct download in Intervention.")
    else:
        review = await session.scalar(
            select(PendingMatch)
            .where(
                PendingMatch.issue_id == row.issue_id,
                PendingMatch.download_url == f"pullbox-file://download/{row.id}",
                PendingMatch.status == PendingMatchStatus.PENDING,
            )
            .with_for_update(of=PendingMatch)
            .execution_options(populate_existing=True)
        )
        if pending_id is not None and (review is None or review.id != pending_id):
            raise ValueError("This recovery no longer matches the download.")
        if review:
            details = review.match_details or {}
            if details.get("source_kind") != "client_file" or details.get("download_id") != row.id:
                raise ValueError("This recovery no longer matches the download.")
            review.status = PendingMatchStatus.REJECTED
            review.resolved_at = datetime.now(UTC)
            review.resolved_by = "user"
            review.match_details = {**details, "resolution_reason": "recovery_dismissed"}
    record_processing_event(row, "dismissed")
    await project_post_processing_operation_progress(session, row)
    await session.flush()


async def finish_file_review(session: AsyncSession, download: DownloadHistory) -> None:
    """Close only this job's Intervention item, including after publication recovery."""
    result = await session.scalar(
        update(PendingMatch)
        .where(
            PendingMatch.issue_id == download.issue_id,
            PendingMatch.download_url == f"pullbox-file://download/{download.id}",
            PendingMatch.status == PendingMatchStatus.PENDING,
        )
        .values(
            status=PendingMatchStatus.APPROVED,
            resolved_at=datetime.now(UTC),
            resolved_by="post-processing",
        )
        .returning(PendingMatch.id)
    )
    if result is not None:
        record_processing_event(download, "recovered")


def last_processing_reason(download: DownloadHistory) -> str | None:
    last = (getattr(download, "recovery_history", None) or [{}])[-1]
    if isinstance(last, dict) and last.get("action") == "post_processing":
        reason = last.get("reason")
        if isinstance(reason, str):
            return reason
    return None


def record_processing_event(download: DownloadHistory, reason: str) -> None:
    if last_processing_reason(download) == reason:
        return
    download.recovery_history = [
        *(download.recovery_history or []),
        {"action": "post_processing", "reason": reason, "at": datetime.now(UTC).isoformat()},
    ]
