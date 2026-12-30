"""Intervention filter normalization and display metadata helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from typing import cast as typing_cast

from sqlalchemy import ColumnElement, and_, case, func, true

from pullbox.core.partial_issue import needs_complete_copy
from pullbox.models.indexer import IndexerConfig
from pullbox.models.issue import Issue
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.services.direct_artifact_pack import RECOVERABLE_PACK_FAILURES
from pullbox.services.issue_acquisition import intervention_lane_clause as intervention_lane_clause
from pullbox.services.issue_acquisition import is_intervention_recovery

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import datetime

INTERVENTION_TABS = {"queue", "recovery", "history", "rejections"}
INTERVENTION_LANES = {"review", "recovery"}
INTERVENTION_CONFIDENCE_FILTERS = {"high", "medium", "low"}
INTERVENTION_PROTOCOL_FILTERS = {"usenet", "torrent", "direct", "dc"}
INTERVENTION_REASON_LABELS = {
    "fuzzy_series": "Fuzzy series match",
    "issue_mismatch": "Issue mismatch",
    "year_mismatch": "Year mismatch",
    "type_mismatch": "Type mismatch",
    "size_warning": "Size warning",
    "needs_review": "Needs review",
}
INTERVENTION_REASON_FILTERS = {key for key in INTERVENTION_REASON_LABELS if key != "needs_review"}
REJECTION_OUTCOMES = {
    "match_rejected": "Rejected for this issue",
    "release_blocklisted": "Release blocklisted",
}
RESOLUTION_OUTCOMES = {
    **REJECTION_OUTCOMES,
    "candidate_not_found": "Release unavailable",
    "metadata_completed": "Metadata recovered",
    "pack_fulfilled_by_library": "Already in library",
    "recovery_replanned": "Recovery restarted",
    "recovery_dismissed": "Recovery dismissed",
    "incomplete_copy_dismissed": "Dismissed (incomplete copy)",
    "metadata_superseded": "Resolved by replacement",
    "file_recovered": "File recovered",
    "queue_confirmed": "Queue confirmed",
    "queue_cancelled": "Request cancelled",
    "download_reconnected": "Download reconnected",
}
# These recovery paths record their outcome in resolved_by, including older rows.
_RECOVERY_RESOLVERS = {
    "post-processing": "file_recovered",
    "queue_confirmed": "queue_confirmed",
    "cancelled": "queue_cancelled",
}
INTERVENTION_OUTCOME_FILTERS = {"approved", "rejected", "expired", *RESOLUTION_OUTCOMES}
INTERVENTION_HISTORY_SORT_OPTIONS = {
    "title",
    "issue",
    "outcome",
    "confidence",
    "protocol",
    "resolved_at",
}
_DIRECT_PROVIDER_LABELS = {
    "pullbox.getcomics": "GetComics",
    "pullbox.annas_archive": "Anna's Archive",
}
_DIRECT_ARTIFACT_HOST_LABELS = {
    "generic_https": "HTTPS",
    "pixeldrain": "PixelDrain",
    "mega": "MEGA",
    "rootz": "Rootz",
    "mediafire": "MediaFire",
    "terabox": "TeraBox",
    "datanodes": "DataNodes",
}


def normalize_intervention_tab(tab: str | None) -> str:
    """Return a valid intervention workspace tab."""
    normalized = (tab or "").strip().lower()
    if normalized in INTERVENTION_TABS:
        return normalized
    return "queue"


def normalize_intervention_lane(lane: str | None) -> str:
    """Return a valid pending-work lane, defaulting to semantic review."""
    normalized = (lane or "").strip().lower()
    return normalized if normalized in INTERVENTION_LANES else "review"


def normalize_intervention_confidence_filter(confidence: str | None) -> str:
    """Return a valid intervention confidence filter."""
    normalized = (confidence or "").strip().lower()
    if normalized in INTERVENTION_CONFIDENCE_FILTERS:
        return normalized
    return ""


def normalize_intervention_reason_filter(reason: str | None) -> str:
    """Return a valid intervention review-reason filter."""
    normalized = (reason or "").strip().lower()
    if normalized in INTERVENTION_REASON_FILTERS:
        return normalized
    return ""


def normalize_intervention_protocol_filter(protocol: str | None) -> str:
    """Return a valid intervention protocol filter."""
    normalized = (protocol or "").strip().lower()
    if normalized in INTERVENTION_PROTOCOL_FILTERS:
        return normalized
    return ""


def normalize_intervention_outcome_filter(outcome: str | None) -> str:
    """Return a valid intervention history outcome filter."""
    normalized = (outcome or "").strip().lower()
    if normalized in INTERVENTION_OUTCOME_FILTERS:
        return normalized
    return ""


def normalize_intervention_history_sort(sort: str | None) -> str:
    """Return a valid intervention history sort value."""
    if not sort:
        return "-resolved_at"
    field = sort.lstrip("-")
    if field not in INTERVENTION_HISTORY_SORT_OPTIONS:
        return "-resolved_at"
    return f"-{field}" if sort.startswith("-") else field


def intervention_source_expr() -> ColumnElement[str]:
    """Return the user-facing source label used by intervention filters."""
    return typing_cast(
        "ColumnElement[str]",
        func.coalesce(
            IndexerConfig.name,
            PendingMatch.match_details["provider_name"].as_string(),
            PendingMatch.match_details["indexer_name"].as_string(),
            "Unknown",
        ),
    )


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


def intervention_review_reason_summary(reason_codes: Sequence[str]) -> str:
    """Compress derived review reasons into one scannable queue summary line."""
    labels = [INTERVENTION_REASON_LABELS.get(code, "Needs review") for code in reason_codes]
    if not labels:
        return "Needs review"
    if len(labels) == 1:
        return labels[0]
    if len(labels) == 2:
        return f"{labels[0]} · {labels[1]}"
    return f"{labels[0]} · {labels[1]} +{len(labels) - 2}"


def _protocol_source() -> ColumnElement[str]:
    """A retained file uses client_file for its actions, not its transfer protocol."""
    details = PendingMatch.match_details
    source = func.coalesce(details["source_kind"].as_string(), "")
    return case(
        (and_(source == "client_file", details["provider_name"].as_string() == "airdcpp"), "dc"),
        else_=source,
    )


def intervention_protocol_clause(protocol: str) -> ColumnElement[bool]:
    """Return the source-method clause without grouping direct rows as Usenet."""
    source_kind = _protocol_source()
    if protocol in {"direct", "dc"}:
        return source_kind == protocol
    if protocol == "torrent":
        return and_(PendingMatch.is_torrent.is_(True), source_kind.not_in(("direct", "dc")))
    return and_(PendingMatch.is_torrent.is_(False), source_kind.not_in(("direct", "dc")))


def intervention_protocol_label(is_torrent: bool, source_kind: str = "") -> str:
    """Return the human-readable protocol label for a pending match."""
    if source_kind == "direct":
        return "Direct"
    if source_kind == "dc":
        return "Direct Connect"
    return "Torrent" if is_torrent else "Usenet"


def intervention_outcome_label(status: str) -> str:
    """Return a human-readable intervention history outcome label."""
    normalized = (status or "").strip().lower()
    if normalized == PendingMatchStatus.APPROVED.value:
        return "Approved"
    if normalized == PendingMatchStatus.REJECTED.value:
        return "Rejected"
    if normalized == PendingMatchStatus.EXPIRED.value:
        return "Expired"
    return normalized.replace("_", " ").title() or "Unknown"


def intervention_match_type_label(match_details: Mapping[str, object] | None) -> str:
    """Return the human-readable match quality label."""
    details = match_details or {}
    match_type = str(details.get("series_match_type") or "").strip().lower()
    if match_type == "exact":
        return "Exact series match"
    if match_type == "fuzzy":
        return "Fuzzy series match"
    return "Needs review"


def intervention_review_reason_clause(reason: str) -> ColumnElement[bool]:
    """Return the SQL clause for a derived review-reason filter."""
    if reason == "fuzzy_series":
        return typing_cast(
            "ColumnElement[bool]",
            PendingMatch.match_details["series_match_type"].as_string() == "fuzzy",
        )
    if reason == "issue_mismatch":
        return typing_cast(
            "ColumnElement[bool]",
            PendingMatch.match_details["issue_match"].as_boolean().is_(False),
        )
    if reason == "year_mismatch":
        return typing_cast(
            "ColumnElement[bool]",
            PendingMatch.match_details["year_match"].as_boolean().is_(False),
        )
    if reason == "type_mismatch":
        return typing_cast(
            "ColumnElement[bool]",
            PendingMatch.match_details["type_match"].as_boolean().is_(False),
        )
    if reason == "size_warning":
        return typing_cast(
            "ColumnElement[bool]",
            PendingMatch.match_details["size_warning"].as_string().is_not(None),
        )
    return typing_cast("ColumnElement[bool]", true())


def intervention_resolved_expr() -> ColumnElement[datetime]:
    """Return the effective resolved timestamp for intervention history."""
    return func.coalesce(PendingMatch.resolved_at, PendingMatch.updated_at)


def get_intervention_history_order_by(sort: str) -> list[ColumnElement[object]]:
    """Build stable ORDER BY clauses for intervention history."""
    normalized_sort = normalize_intervention_history_sort(sort)
    sort_desc = normalized_sort.startswith("-")
    sort_field = normalized_sort[1:] if sort_desc else normalized_sort

    outcome_sort = case(
        (PendingMatch.status == PendingMatchStatus.APPROVED, 0),
        (PendingMatch.status == PendingMatchStatus.REJECTED, 1),
        (PendingMatch.status == PendingMatchStatus.EXPIRED, 2),
        else_=3,
    )
    source_kind = _protocol_source()
    protocol_sort = case(
        (source_kind == "dc", 3),
        (source_kind == "direct", 2),
        (PendingMatch.is_torrent.is_(True), 0),
        else_=1,
    )
    resolved_sort = intervention_resolved_expr()

    sort_map: dict[str, ColumnElement[object]] = {
        "title": typing_cast("ColumnElement[object]", PendingMatch.release_title),
        "issue": typing_cast("ColumnElement[object]", Issue.issue_number),
        "outcome": typing_cast("ColumnElement[object]", outcome_sort),
        "confidence": typing_cast("ColumnElement[object]", PendingMatch.confidence),
        "protocol": typing_cast("ColumnElement[object]", protocol_sort),
        "resolved_at": typing_cast("ColumnElement[object]", resolved_sort),
    }

    primary = sort_map.get(sort_field, resolved_sort)
    if sort_desc:
        primary = typing_cast("ColumnElement[object]", primary.desc())
    else:
        primary = typing_cast("ColumnElement[object]", primary.asc())

    return [
        primary,
        typing_cast("ColumnElement[object]", resolved_sort.desc()),
        typing_cast("ColumnElement[object]", PendingMatch.id.desc()),
    ]


def intervention_resolution_expr() -> ColumnElement[str]:
    return func.coalesce(
        PendingMatch.match_details["resolution_reason"].as_string(),
        case(_RECOVERY_RESOLVERS, value=PendingMatch.resolved_by),
    )


def build_intervention_item_meta(pending_match: Any) -> dict[str, object]:
    """Build derived display metadata for intervention queue/history items."""
    details = getattr(pending_match, "match_details", None) or {}
    reason_codes = intervention_review_reason_codes(details)
    reason_labels = [INTERVENTION_REASON_LABELS.get(code, "Needs review") for code in reason_codes]
    similarity = details.get("series_similarity")
    similarity_pct = None
    if isinstance(similarity, float | int):
        similarity_pct = round(float(similarity) * 100, 1)

    indexer = getattr(pending_match, "indexer", None)
    if details.get("source_kind") == "direct":
        source_label = _direct_source_label(details)
    else:
        source_label = (
            indexer.name
            if indexer is not None
            else str(details.get("provider_name") or details.get("indexer_name") or "Unknown")
        )

    lane = "recovery" if is_intervention_recovery(details) else "review"
    size_recovery = (
        lane == "recovery" and details.get("failure_code") == "artifact_resource_safety_review"
    )
    safety_block = details.get("safety_block")
    safety_block = safety_block if isinstance(safety_block, dict) else {}
    file_recovery = details.get("source_kind") == "client_file"
    identity_recovery = lane == "recovery" and details.get("failure_code") == "direct_file_identity"
    replacement = not file_recovery and needs_complete_copy(
        details, getattr(pending_match, "release_title", None)
    )
    # Use the evidence saved at search time, not today's metadata or preferences.
    notes = details.get("review_notes")
    messages = list(
        dict.fromkeys(
            value.strip()
            for value in (
                details.get("review_reason"),
                *(notes if isinstance(notes, list) else []),
                details.get("size_warning"),
            )
            if isinstance(value, str) and value.strip()
        )
    )
    if not messages:
        messages = [intervention_review_reason_summary(reason_codes)]
    return {
        "replacement_recovery": lane == "recovery" and replacement,
        "identity_recovery": identity_recovery,
        "pack_recovery": lane == "recovery"
        and details.get("failure_code") in RECOVERABLE_PACK_FAILURES,
        "pack_review_reason": str(details.get("pack_review_reason") or ""),
        "size_recovery": size_recovery,
        "safety_recovery": size_recovery
        or (lane == "recovery" and details.get("failure_class") == "safety"),
        "size_review_reason": str(safety_block.get("reason") or "") if size_recovery else "",
        "can_allow_size": size_recovery
        and safety_block.get("kind") == "archive_decompressed_size"
        and safety_block.get("overrideable") is True,
        "protocol_label": intervention_protocol_label(
            bool(pending_match.is_torrent),
            "dc"
            if file_recovery and details.get("provider_name") == "airdcpp"
            else str(details.get("source_kind") or ""),
        ),
        "outcome_label": RESOLUTION_OUTCOMES.get(
            str(
                details.get("resolution_reason")
                or _RECOVERY_RESOLVERS.get(getattr(pending_match, "resolved_by", ""))
            ),
            intervention_outcome_label(str(pending_match.status)),
        ),
        "review_reason_codes": reason_codes,
        "review_reason_labels": reason_labels,
        "review_reason_summary": messages[0],
        "review_additional": messages[1:],
        "match_type_label": intervention_match_type_label(details),
        "similarity_pct": similarity_pct,
        "source_label": source_label.strip() or "Unknown",
        "rejection_reason": str(details.get("rejection_reason") or "").strip(),
        "lane": lane,
        "recovery_summary": (
            messages[0]
            if file_recovery or identity_recovery
            else "Incomplete copy: replacement needed"
            if lane == "recovery" and replacement
            else _direct_recovery_summary(details)
            if lane == "recovery"
            else ""
        ),
        "metadata_recovery": lane == "recovery"
        and details.get("failure_code") == "direct_metadata_review_required",
    }


def _direct_source_label(details: dict[str, object]) -> str:
    """Format a direct provider and selected artifact host for review UI."""
    provider_identity = str(details.get("provider_identity") or "").strip()
    provider_name = str(details.get("provider_name") or provider_identity or "Unknown").strip()
    provider_label = _DIRECT_PROVIDER_LABELS.get(
        provider_identity or provider_name,
        _DIRECT_PROVIDER_LABELS.get(provider_name, provider_name),
    )
    host_kind = str(details.get("artifact_host_kind") or "").strip()
    host_label = _DIRECT_ARTIFACT_HOST_LABELS.get(
        host_kind,
        host_kind.replace("_", " ").title(),
    )
    return f"{provider_label} via {host_label}" if host_label else provider_label


def _direct_recovery_summary(details: dict[str, object]) -> str:
    """Describe the acquisition failure without implying the semantic match was wrong."""
    if details.get("source_kind") == "dc":
        from pullbox.services.airdcpp_recovery import RECOVERY_MESSAGES

        return RECOVERY_MESSAGES.get(
            str(details.get("failure_code")), "AirDC++ request needs review."
        )
    if details.get("failure_code") == "direct_pack_ownership_changed":
        return "Library ownership changed during pack import; recheck the retained pack"
    if details.get("failure_code") == "direct_pack_member_metadata":
        return str(details.get("pack_review_reason") or "A pack member needs metadata review")
    if details.get("failure_code") in RECOVERABLE_PACK_FAILURES:
        return "Downloaded pack needs issue review; no new download is needed"
    if details.get("failure_code") == "direct_metadata_review_required":
        return "Downloaded file needs metadata review; no new download is needed"
    if details.get("failure_code") == "artifact_resource_safety_review":
        return "Downloaded file needs size approval"
    if details.get("failure_class") == "safety":
        return "Downloaded file needs safety review"
    host = _DIRECT_ARTIFACT_HOST_LABELS.get(
        str(details.get("artifact_host_kind") or "").strip(),
        "Artifact host",
    )
    failure = str(details.get("failure_class") or "").strip()
    if failure == "artifact_host_auth_required":
        return f"{host} authentication required"
    if failure == "resolver":
        return f"{host} route changed or needs challenge resolution"
    if failure == "permanent_mirror":
        return f"{host} mirror is no longer available"
    if failure == "quota":
        return f"{host} quota is currently unavailable"
    return "Download route needs recovery"
