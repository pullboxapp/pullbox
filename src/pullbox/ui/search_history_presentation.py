"""Present historical decisions separately from today's Intervention queue."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import lazyload

from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.services.issue_acquisition import intervention_lane_clause
from pullbox.services.search_history import source_warnings

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.search_log import SearchLog


_STATUS = {
    "running": "Searching",
    "cancelled": "Cancelled",
    "failed": "Failed",
    "error": "Failed",
    "no_longer_eligible": "No longer eligible",
    "pending_exists": "Review already existed",
    "already_downloading": "Already downloading",
    "already_owned": "Already owned",
    "no_clients": "No search sources configured",
    "no_indexers": "No indexers configured",
    "no_wanted": "No wanted issues",
    "series_not_found": "Series not found",
    "source_unavailable": "Source unavailable",
    "retry_pending": "Awaiting retry",
    "unconfirmed": "Submission unconfirmed",
}
_SOURCE = {"indexer": "Indexers", "direct": "Direct", "dc": "AirDC++", "other": "Other sources"}
_REASONS = {
    "source_contract_changed": "Unexpected response format",
    "source_quota_limited": "Quota reached",
    "source_unavailable": "Source unavailable",
    "skipped": "Skipped during cooldown",
    "timeout": "Request timed out",
    "dispatch_timeout": "Search timed out",
    "deferred_cooldown": "Deferred during cooldown",
    "zero_hubs": "No connected hubs",
    "partial": "Some results unavailable",
    "failed": "Search failed",
}


def history_status(log: SearchLog) -> str:
    details = log.details or {}
    state = details.get("run_state")
    action = details.get("action_status")
    if state in _STATUS:
        return _STATUS[state]
    if action in _STATUS:
        return _STATUS[action]
    if log.results_queued:
        return "Sent to Intervention"
    if log.results_grabbed:
        return "Sent to download client"
    if not log.results_found:
        return "No results"
    if action in ("no_match", "no_results") or log.results_found == log.results_rejected:
        return "No match"
    return "Matches found" if log.best_confidence else "Complete"


def source_breakdown(log: SearchLog) -> list[str]:
    details = log.details or {}
    if counts := details.get("source_counts"):
        return [
            f"{_SOURCE[k]}: {v['found']} found, {v['matched']} matched, {v['rejected']} rejected"
            for k, v in counts.items()
            if k in _SOURCE
        ]
    # Pre-summary rows split indexer counts from totals inconsistently.
    raw = {
        "indexer": details.get("results_count"),
        "direct": details.get("direct_results_count"),
        "dc": details.get("dc_results_count"),
    }
    known = {k: v for k, v in raw.items() if type(v) is int and v >= 0}
    remaining = log.results_found - sum(known.values())
    if not known or remaining < 0:
        return []
    if remaining:
        known["other"] = remaining
    return [f"{_SOURCE[k]}: {v} found" for k, v in known.items()]


def warning_labels(details: dict[str, Any]) -> list[str]:
    return [
        f"{w['source']}: {_REASONS.get(w['code'], 'Source unavailable')}"
        for w in source_warnings(details)
    ]


async def pending_reviews(session: AsyncSession, logs: list[SearchLog]) -> dict[int, int]:
    reviews = [log for log in logs if log.results_queued == 1]
    if not reviews:
        return {}
    rows = (
        await session.scalars(
            select(PendingMatch)
            .options(lazyload("*"))
            .where(
                PendingMatch.issue_id.in_({log.issue_id for log in reviews}),
                PendingMatch.status == PendingMatchStatus.PENDING,
                intervention_lane_clause("review"),
            )
        )
    ).all()
    result = {}
    for log in reviews:
        ids = [p.id for p in rows if _same_review(log, p)]
        if len(ids) == 1:
            result[log.id] = ids[0]
    return result


def _same_review(log: SearchLog, pending: PendingMatch) -> bool:
    if log.issue_id != pending.issue_id:
        return False
    details = log.details or {}
    if "pending_match_id" in details:
        review_id = details["pending_match_id"]
        return type(review_id) is int and review_id == pending.id
    # Older indexer reviews have no foreign key. Never link on issue alone.
    best = details.get("best_match") or {}
    meta = pending.match_details or {}
    return (
        details.get("acquisition_method") == "indexer"
        and not meta.get("source_kind")
        and log.created_at <= pending.created_at <= log.updated_at
        and best.get("title") == pending.release_title
        and bool(best.get("indexer"))
        and best["indexer"] == meta.get("indexer_name")
        and best.get("size_bytes") is not None
        and best["size_bytes"] == pending.file_size
        and log.best_confidence == pending.confidence
    )
