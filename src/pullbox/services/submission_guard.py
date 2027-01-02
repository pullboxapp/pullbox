"""Durable client-handoff reservations. Never persist the client URL or a second release URL."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, or_, select, update

from pullbox.core.exceptions import ValidationError
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


AUTO_WINDOW = timedelta(minutes=30)
AIRDC_RETRY_PENDING = "Checking AirDC++ for the reviewed retry. Do not resubmit."
UNCONFIRMED = (
    "The download client did not confirm this request. Check its queue and history. "
    "Clear the hold in Downloads only if the request was not accepted."
)


class SubmissionHeldError(ValidationError):
    """Another request for the same issue could already be at the client."""


def download_automation_allowed() -> ColumnElement[bool]:
    """Client pauses are polled; a historical backup is not a client pause."""
    held: ColumnElement[bool] = DownloadHistory.submission_hold["restore_hold"].as_boolean()
    return held.is_not(True)


def recoverable_filesystem_failure() -> ColumnElement[bool]:
    return (
        (DownloadHistory.state == DownloadState.FAILED)
        & (DownloadHistory.download_client != DownloadClientType.DIRECT)
        & DownloadHistory.imported_at.is_(None)
        & or_(
            DownloadHistory.error_message.contains("Operation not permitted"),
            DownloadHistory.error_message.contains("Input/output error"),
            DownloadHistory.error_message.contains("Not a directory"),
        )
    )


def is_submission_hold(row: DownloadHistory) -> bool:
    return (
        row.state == DownloadState.QUEUED
        and (row.error_message == UNCONFIRMED or row.submission_hold is not None)
        and not row.external_id
        and row.download_client not in {DownloadClientType.DIRECT, DownloadClientType.AIRDCPP}
    )


@dataclass(frozen=True)
class RecoveryStatus:
    label: str
    message: str
    last_checked: datetime | None = None
    needs_review: bool = False


def _timestamp(value: object) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else None


def recovery_status(row: DownloadHistory) -> RecoveryStatus | None:
    """Both surfaces show the same safe explanation, never raw client responses."""
    if (
        row.state == DownloadState.QUEUED
        and row.download_client == DownloadClientType.AIRDCPP
        and row.error_message == AIRDC_RETRY_PENDING
        and not row.external_id
    ):
        return RecoveryStatus("Checking AirDC++", AIRDC_RETRY_PENDING)
    if not is_submission_hold(row):
        return None
    if awaiting_client(row):
        return RecoveryStatus("Sending to client", "Waiting for the client to confirm the request.")
    details = row.submission_hold or {}
    last = _timestamp(details.get("last_checked"))
    reason = str(details.get("check_result", ""))
    if details.get("manual"):
        message = {
            "multiple": "Several transfers match this request.",
            "shared": "Multiple requests match the same transfer.",
            "unusable": "The matching transfer is in an unsupported or failed state.",
            "conflict": "The transfer is already tracked or the library target changed.",
        }.get(reason, "The transfer could not be uniquely verified.")
        return RecoveryStatus("Needs review", message + " Review matches in Downloads.", last, True)
    started = _timestamp(details.get("started"))
    if details.get("review_id") or not details:
        started = row.created_at
    if started and started < datetime.now(UTC) - AUTO_WINDOW:
        return RecoveryStatus(
            "Checks expired",
            "Automatic checks ended after 30 minutes. Review the client queue and history "
            "before clearing the hold.",
            last,
            True,
        )
    if not row.download_client_config_id or reason == "unverified" or not started or not details:
        return RecoveryStatus(
            "Needs review",
            "The original client or request could not be verified. Clear the hold only if "
            "the client did not accept it.",
            last,
            True,
        )
    message = {
        "unavailable": "Client unavailable. Pullbox will check again without resending.",
        "missing": "No exact match yet. Pullbox will check again without resending.",
    }.get(reason, "Pullbox will check for an exact match without resending the request.")
    return RecoveryStatus("Checking client", message, last)


def awaiting_client(row: DownloadHistory) -> bool:
    """Allow a normal add to finish before exposing recovery after an interrupted process."""
    if row.state != DownloadState.QUEUED or row.error_message or not row.submission_hold:
        return False
    started = _timestamp(row.submission_hold.get("started"))
    return started is not None and started > datetime.now(UTC) - timedelta(minutes=2)


def download_identity(row: DownloadHistory) -> str:
    identity = (
        row.id,
        row.issue_id,
        row.indexer_id,
        row.download_client_config_id,
        row.download_client.value,
        row.protocol.value,
        row.title,
        row.download_url,
        row.file_size,
        row.replace_existing_file,
    )
    return hashlib.sha256(repr(identity).encode()).hexdigest()


async def replacement_identity(session: AsyncSession, issue_id: int) -> str | None:
    files = (
        await session.execute(
            select(
                LibraryFile.id,
                LibraryFile.file_path,
                LibraryFile.file_hash,
                LibraryFile.file_size,
                LibraryFile.file_modified_at,
            ).where(LibraryFile.issue_id == issue_id)
        )
    ).all()
    if len(files) != 1:
        return None
    return hashlib.sha256(repr(tuple(files[0])).encode()).hexdigest()


async def check_submission_slot(session: AsyncSession, issue_id: int) -> None:
    # The issue lock serializes stale search results, repeated clicks and retry workers.
    await session.execute(
        update(Issue).where(Issue.id == issue_id).values(updated_at=Issue.updated_at)
    )
    if await held_download_id(session, issue_id) is not None:
        raise SubmissionHeldError(
            "An earlier request is unconfirmed. Check Downloads before trying again."
        )


async def held_download_id(session: AsyncSession, issue_id: int) -> int | None:
    return await session.scalar(
        select(DownloadHistory.id)
        .where(
            DownloadHistory.issue_id == issue_id,
            DownloadHistory.state == DownloadState.QUEUED,
            DownloadHistory.external_id.is_(None),
            (DownloadHistory.error_message == UNCONFIRMED)
            | DownloadHistory.submission_hold.is_not(None),
        )
        .limit(1)
    )


async def reserve_handoff(
    session: AsyncSession,
    row: DownloadHistory,
    evidence: dict[str, object],
    *,
    retry: bool,
) -> None:
    """Commit before client I/O so cancellation or a crash cannot undo the reservation."""
    row.submission_hold = {
        **evidence,
        "identity": download_identity(row),
        "started": datetime.now(UTC).isoformat(),
        "retry": retry,
        "replacement": await replacement_identity(session, row.issue_id)
        if row.replace_existing_file
        else None,
    }
    row.error_message = None
    row.max_retries = 0
    from pullbox.services.download_operation_progress import project_download_operation_progress

    await project_download_operation_progress(session, row)
    await session.commit()


async def claim_response(
    session: AsyncSession,
    row: DownloadHistory,
    reference: str,
    *,
    review: PendingMatch | None = None,
) -> bool:
    """A late reply cannot overwrite a manual decision, reconciliation or another attempt."""
    claimed = await session.scalar(
        update(DownloadHistory)
        .where(
            DownloadHistory.id == row.id,
            DownloadHistory.state == DownloadState.QUEUED,
            DownloadHistory.external_id.is_(None),
            DownloadHistory.submission_hold["reference"].as_string() == reference,
        )
        .values(updated_at=DownloadHistory.updated_at)
        .returning(DownloadHistory.id)
    )
    if claimed is None or review is None:
        return claimed is not None
    current = await session.scalar(
        select(PendingMatch)
        .where(
            PendingMatch.id == review.id,
            PendingMatch.status == PendingMatchStatus.PENDING,
            PendingMatch.issue_id == row.issue_id,
            PendingMatch.release_title == row.title,
            PendingMatch.download_url == row.download_url,
            PendingMatch.match_details["submission_hold"]["download_id"].as_integer() == row.id,
            PendingMatch.match_details["submission_hold"]["reference"].as_string() == reference,
        )
        .execution_options(populate_existing=True)
        .with_for_update(of=PendingMatch)
    )
    return current is not None
