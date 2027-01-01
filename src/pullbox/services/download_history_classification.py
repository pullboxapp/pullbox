"""Shared query helpers for download and post-processing history classification."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import String, and_, cast, literal, not_, or_, select

from pullbox.models.direct_acquisition import (
    DirectAcquisitionAttempt,
    DirectAcquisitionState,
    DirectArtifactFailureClass,
)
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.issue import Issue
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.services.issue_acquisition import acquiring, registered_file

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement


DOWNLOAD_QUEUE_STATES = (
    DownloadState.QUEUED,
    DownloadState.SENT,
    DownloadState.DOWNLOADING,
    DownloadState.FINALIZING,
    DownloadState.PAUSED,
    DownloadState.RETRY_PENDING,
)


async def retry_barriers(
    session: AsyncSession, history: Sequence[DownloadHistory]
) -> dict[int, str]:
    """Ordinary history retries are not permission to replace another acquisition."""
    ids = {row.issue_id for row in history if row.state == DownloadState.FAILED}
    if not ids:
        return {}
    rows = await session.execute(
        select(Issue.id, registered_file(), acquiring()).where(Issue.id.in_(ids))
    )
    return {
        iid: "Already owned" if owned else "In progress"
        for iid, owned, busy in rows
        if owned or busy
    }


def awaiting_import_clause() -> ColumnElement[bool]:
    return and_(
        DownloadHistory.state == DownloadState.COMPLETED,
        DownloadHistory.imported_at.is_(None),
    )


def cancelled_download_clause() -> ColumnElement[bool]:
    """Match user-cancelled download rows."""
    return and_(
        DownloadHistory.state == DownloadState.FAILED,
        DownloadHistory.error_message == "Cancelled by user",
    )


def post_processing_active_clause() -> ColumnElement[bool]:
    """Match downloads actively being post-processed."""
    return or_(
        DownloadHistory.state == DownloadState.POST_PROCESSING,
        and_(
            DownloadHistory.state == DownloadState.COMPLETED,
            DownloadHistory.imported_at.is_(None),
            DownloadHistory.downloaded_path.is_not(None),
        ),
    )


def post_processing_success_clause() -> ColumnElement[bool]:
    """Match rows that completed download and imported into the library."""
    return or_(
        DownloadHistory.state == DownloadState.IMPORTED,
        and_(
            DownloadHistory.state == DownloadState.COMPLETED,
            DownloadHistory.imported_at.is_not(None),
        ),
    )


def post_processing_failure_clause() -> ColumnElement[bool]:
    """Match failed post-processing runs after the download completed."""
    return and_(
        DownloadHistory.state == DownloadState.FAILED,
        or_(
            DownloadHistory.downloaded_path.is_not(None),
            and_(
                DownloadHistory.download_client == DownloadClientType.DIRECT,
                DownloadHistory.final_path.is_not(None),
            ),
        ),
        or_(
            DownloadHistory.error_message.is_(None),
            DownloadHistory.error_message != "Cancelled by user",
        ),
    )


def download_history_clause() -> ColumnElement[bool]:
    """Match rows that belong in download history, not post-processing history."""
    return or_(
        awaiting_import_clause(),
        and_(
            DownloadHistory.state == DownloadState.FAILED,
            not_(post_processing_failure_clause()),
        ),
    )


def post_processing_history_clause() -> ColumnElement[bool]:
    """Match imported rows and processing failures for the post-processing page."""
    return or_(
        post_processing_success_clause(),
        post_processing_failure_clause(),
    )


async def pending_direct_metadata_reviews(
    session: AsyncSession, history: Sequence[DownloadHistory]
) -> dict[int, int]:
    """Link visible history rows to their own pending recovery, not another grab of the issue."""
    by_source = {
        (row.issue_id, row.download_url, row.external_id): row.id
        for row in history
        if row.download_client == DownloadClientType.DIRECT
        and row.state == DownloadState.FAILED
        and row.imported_at is None
        and row.download_url
    }
    if not by_source:
        return {}
    attempt = DirectAcquisitionAttempt
    code = "direct_metadata_review_required"
    rows = await session.execute(
        select(
            PendingMatch.id,
            PendingMatch.issue_id,
            PendingMatch.download_url,
            PendingMatch.match_details,
            attempt.id,
            attempt.plan_snapshot["paired_metadata_copy"],
        )
        .select_from(PendingMatch)
        .join(
            attempt,
            and_(
                attempt.issue_id == PendingMatch.issue_id,
                PendingMatch.download_url
                == literal("pullbox-direct://attempt/") + cast(attempt.id, String),
            ),
        )
        .where(
            PendingMatch.download_url.in_([url for _, url, _ in by_source]),
            PendingMatch.status == PendingMatchStatus.PENDING,
            attempt.state == DirectAcquisitionState.INTERVENTION,
            attempt.failure_class == DirectArtifactFailureClass.POST_PROCESS,
            attempt.failure_code == code,
        )
    )
    reviews = {}
    for pending_id, issue_id, url, details, attempt_id, marker in rows:
        history_id = by_source.get((issue_id, url, f"direct:{attempt_id}"))
        if (
            history_id is not None
            and isinstance(details, dict)
            and details.get("source_kind") == "direct"
            and details.get("failure_code") == code
            and type(details.get("direct_attempt_id")) is int
            and details["direct_attempt_id"] == attempt_id
            and isinstance(marker, dict)
            and type(marker.get("file_id")) is int
        ):
            reviews[history_id] = pending_id
    return reviews
