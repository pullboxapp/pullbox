"""Bind client recovery to one retained registration, not merely a matching pathname."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import String, cast, literal, or_, select, update

from pullbox.core.exceptions import ValidationError
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.library import LibraryFileStorageMode
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus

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
                & PendingMatch.match_details["failure_class"].as_string().is_not(None),
            ),
        )
        .exists()
    )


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
