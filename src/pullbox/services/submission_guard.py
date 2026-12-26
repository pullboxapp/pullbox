"""Durable client-handoff reservations. Never persist the client URL or a second release URL."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select, update

from pullbox.core.exceptions import ValidationError
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


UNCONFIRMED = (
    "The download client did not confirm this request. Check its queue and history. "
    "Clear the hold in Downloads only if the request was not accepted."
)


class SubmissionHeldError(ValidationError):
    """Another request for the same issue could already be at the client."""


def awaiting_client(row: DownloadHistory) -> bool:
    """Allow a normal add to finish before exposing recovery after an interrupted process."""
    if row.state != DownloadState.QUEUED or row.error_message or not row.submission_hold:
        return False
    try:
        started = datetime.fromisoformat(str(row.submission_hold.get("started")))
    except ValueError:
        return False
    return started.tzinfo is not None and started > datetime.now(UTC) - timedelta(minutes=2)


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
    await session.commit()


async def claim_response(session: AsyncSession, row: DownloadHistory, reference: str) -> bool:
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
    return claimed is not None
