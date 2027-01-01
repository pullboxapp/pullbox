"""Issue-level evidence shared by monitoring, search and Pull List counts."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, String, and_, cast, exists, func, or_

from pullbox.models.direct_acquisition import DirectAcquisitionAttempt, DirectAcquisitionState
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile
from pullbox.models.pending_match import InterventionDecision, PendingMatch, PendingMatchStatus
from pullbox.services.direct_artifact_pack import RECOVERABLE_PACK_FAILURES

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sqlalchemy.sql.selectable import Exists


def registered_file() -> ColumnElement[bool]:
    # Separate probes keep SQLite on the primary and secondary issue indexes.
    return exists().where(LibraryFile.issue_id == Issue.id).correlate(Issue) | exists().where(
        LibraryFile.copy_issue_id == Issue.id
    ).correlate(Issue)


def active_issue_download(*, excluding: int | None = None) -> Exists:
    """A completed download still owns the issue until it has been imported."""
    active = exists().where(
        DownloadHistory.issue_id == Issue.id,
        or_(
            DownloadHistory.state.in_(
                (
                    DownloadState.QUEUED,
                    DownloadState.SENT,
                    DownloadState.DOWNLOADING,
                    DownloadState.FINALIZING,
                    DownloadState.PAUSED,
                    DownloadState.RETRY_PENDING,
                    DownloadState.POST_PROCESSING,
                )
            ),
            and_(
                DownloadHistory.state == DownloadState.COMPLETED,
                DownloadHistory.imported_at.is_(None),
            ),
        ),
    )
    active = active.correlate(Issue)
    return active if excluding is None else active.where(DownloadHistory.id != excluding)


def active_direct_download(
    *, excluding: int | None = None, search_log_id: int | None = None
) -> Exists:
    attempt = DirectAcquisitionAttempt
    active = (
        exists()
        .where(
            attempt.issue_id == Issue.id,
            attempt.state.in_(
                (
                    DirectAcquisitionState.RESOLVING,
                    DirectAcquisitionState.PLANNED,
                    DirectAcquisitionState.QUEUED,
                    DirectAcquisitionState.DOWNLOADING,
                    DirectAcquisitionState.VALIDATING,
                    DirectAcquisitionState.POST_PROCESSING,
                    DirectAcquisitionState.RETRY_PENDING,
                    DirectAcquisitionState.PAUSED,
                )
            ),
        )
        .correlate(Issue)
    )
    if search_log_id is not None:
        # Only this search's unsubmitted plan may proceed at the dispatch check.
        active = active.where(
            or_(
                attempt.state != DirectAcquisitionState.PLANNED,
                attempt.search_log_id.is_distinct_from(search_log_id),
            )
        )
    return active if excluding is None else active.where(attempt.id != excluding)


def acquiring(*, search_log_id: int | None = None) -> ColumnElement[bool]:
    return active_issue_download() | active_direct_download(search_log_id=search_log_id)


_RECOVERY_SOURCES = ("direct", "dc", "client_file")
# Older direct rows can have a retained artifact but no failure class.
_DIRECT_RECOVERY_CODES = RECOVERABLE_PACK_FAILURES | {
    "direct_metadata_review_required",
    "direct_file_identity",
    "artifact_resource_safety_review",
}


def intervention_review_reason_codes(match_details: Mapping[str, object] | None) -> list[str]:
    """Return ordered review reasons derived from pending-match details."""
    details = match_details or {}
    reasons: list[str] = []

    if str(details.get("series_match_type") or "").strip().lower() == "fuzzy":
        reasons.append("fuzzy_series")
    if details.get("issue_match") is False:
        reasons.append("issue_mismatch")
    if details.get("year_match") is False:
        reasons.append("year_mismatch")
    if details.get("type_match") is False:
        reasons.append("type_mismatch")
    if details.get("size_warning"):
        reasons.append("size_warning")

    return reasons or ["needs_review"]


def is_intervention_recovery(details: dict[str, object]) -> bool:
    source = details.get("source_kind")
    return (source in _RECOVERY_SOURCES and bool(details.get("failure_class"))) or (
        source == "direct" and str(details.get("failure_code")) in _DIRECT_RECOVERY_CODES
    )


def intervention_lane_clause(lane: str) -> ColumnElement[bool]:
    """Separate failed acquisitions from match decisions on every review surface."""
    source_kind = func.coalesce(PendingMatch.match_details["source_kind"].as_string(), "")
    failure_class = func.coalesce(PendingMatch.match_details["failure_class"].as_string(), "")
    failure_code = func.coalesce(PendingMatch.match_details["failure_code"].as_string(), "")
    recovery = or_(
        and_(source_kind.in_(_RECOVERY_SOURCES), failure_class != ""),
        and_(source_kind == "direct", failure_code.in_(_DIRECT_RECOVERY_CODES)),
    )
    return recovery if lane == "recovery" else ~recovery


def no_submission_hold() -> ColumnElement[bool]:
    """An incomplete hold must not make a submission actionable again."""
    hold: ColumnElement[str] = PendingMatch.match_details["submission_hold"].as_string()
    return hold.is_(None)


def pending_review(*, search_log_id: int | None = None) -> ColumnElement[bool]:
    pending = (
        exists()
        .where(
            PendingMatch.issue_id == Issue.id,
            PendingMatch.status == PendingMatchStatus.PENDING,
        )
        .correlate(Issue)
    )
    # Approval can create a successor attempt, leaving the original at Intervention.
    attempt = DirectAcquisitionAttempt
    resolved = (
        exists()
        .where(
            PendingMatch.issue_id == attempt.issue_id,
            PendingMatch.status != PendingMatchStatus.PENDING,
            PendingMatch.match_details["direct_attempt_id"].as_string() == cast(attempt.id, String),
        )
        .correlate(attempt)
    )
    closed = (
        exists()
        .where(
            InterventionDecision.direct_attempt_id == attempt.id,
            InterventionDecision.issue_id == attempt.issue_id,
        )
        .correlate(attempt)
    )
    unresolved = (
        exists()
        .where(
            attempt.issue_id == Issue.id,
            attempt.state == DirectAcquisitionState.INTERVENTION,
            ~resolved,
            ~closed,
        )
        .correlate(Issue)
    )
    if search_log_id is not None:
        # The planner records Intervention before the router creates its review.
        unresolved = unresolved.where(attempt.search_log_id.is_distinct_from(search_log_id))
    return pending | unresolved


def available_for_monitoring(*, search_log_id: int | None = None) -> ColumnElement[bool]:
    """A review holds searches, not the user's intent to monitor an issue."""
    return and_(
        Issue.manual_skip.is_(False), ~registered_file(), ~acquiring(search_log_id=search_log_id)
    )
