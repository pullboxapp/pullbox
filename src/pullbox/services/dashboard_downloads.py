"""Current exceptions are a projection, not a rewrite of download history."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import String, and_, cast, exists, func, literal, or_, select
from sqlalchemy.orm import aliased, joinedload

from pullbox.core.partial_issue import QUIET_METADATA_RECOVERY_MESSAGES
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile
from pullbox.models.operation_progress import (
    OperationProgress,
    OperationProgressState,
    OperationProgressType,
)
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.services.direct_artifact_pack import PACK_FULFILLED_MESSAGE
from pullbox.services.download_history_classification import post_processing_failure_clause
from pullbox.services.post_processing_recovery import dismissed_recovery, pending_file_review
from pullbox.services.submission_guard import UNCONFIRMED, recovery_status

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.submission_guard import RecoveryStatus


def current_failure(session: AsyncSession) -> ColumnElement[bool]:
    """Require positive evidence before hiding a failed transfer or a saved file."""
    d = DownloadHistory
    same_issue = or_(LibraryFile.issue_id == d.issue_id, LibraryFile.copy_issue_id == d.issue_id)
    later = aliased(DownloadHistory)
    imported = exists().where(
        later.issue_id == d.issue_id,
        later.state.in_((DownloadState.IMPORTED, DownloadState.COMPLETED)),
        func.coalesce(later.imported_at, later.completed_at, later.updated_at)
        > func.coalesce(d.completed_at, d.updated_at),
        or_(later.imported_at.is_not(None), later.state == DownloadState.IMPORTED),
    )
    acknowledged = exists().where(
        OperationProgress.operation_type == OperationProgressType.POST_PROCESSING,
        OperationProgress.operation_key == cast(d.id, String),
        OperationProgress.state == OperationProgressState.FAILED,
        OperationProgress.acknowledged_at.is_not(None),
    )
    processing = post_processing_failure_clause()
    saved = exists().where(same_issue, LibraryFile.file_path == d.final_path)
    recovered_transfer = and_(
        ~processing, ~d.replace_existing_file, imported, exists().where(same_issue)
    )
    # Intervention owns these actions. Never hide a different attempt for the same issue.
    dc_review = exists().where(
        PendingMatch.issue_id == d.issue_id,
        PendingMatch.status == PendingMatchStatus.PENDING,
        PendingMatch.download_url == literal("airdcpp-recovery://download/") + cast(d.id, String),
    )
    return and_(
        d.state == DownloadState.FAILED,
        or_(d.error_message.is_(None), d.error_message != "Cancelled by user"),
        or_(
            d.download_client != DownloadClientType.DIRECT,
            d.error_message.is_(None),
            d.error_message.not_in((PACK_FULFILLED_MESSAGE, *QUIET_METADATA_RECOVERY_MESSAGES)),
        ),
        ~pending_file_review(),
        ~dismissed_recovery(session),
        ~dc_review,
        ~recovered_transfer,
        ~(processing & saved & acknowledged),
    )


async def download_exceptions(
    session: AsyncSession,
) -> list[tuple[DownloadHistory, bool, RecoveryStatus | None]]:
    """Keep actionable client holds visible even when older than the recent failures."""
    d = DownloadHistory
    statement = (
        select(d, post_processing_failure_clause())
        .options(joinedload(d.issue).joinedload(Issue.series))
        .order_by(d.updated_at.desc(), d.id.desc())
    )
    holds = await session.execute(
        statement.where(
            d.state == DownloadState.QUEUED,
            or_(d.submission_hold.is_not(None), d.error_message == UNCONFIRMED),
        )
    )
    results: list[tuple[DownloadHistory, bool, RecoveryStatus | None]] = []
    for download, _ in holds:
        status = recovery_status(download)
        if status and status.needs_review:
            results.append((download, False, status))
    recent = await session.execute(
        statement.where(
            or_(
                current_failure(session),
                d.state.in_((DownloadState.RETRY_PENDING, DownloadState.PAUSED)),
            )
        ).limit(5)
    )
    results.extend((download, processing, None) for download, processing in recent)
    return results
