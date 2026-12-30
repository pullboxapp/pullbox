"""Intervention queue and history context loaders."""

from __future__ import annotations

import re
from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.orm import joinedload

from pullbox.core.db_utils import escape_like
from pullbox.core.search_preferences import PUBLICATION_LABELS
from pullbox.models.indexer import IndexerConfig
from pullbox.models.issue import Issue
from pullbox.models.pending_match import InterventionDecision, PendingMatch, PendingMatchStatus
from pullbox.models.series import Series
from pullbox.services.direct_pack_review import legacy_pack_review_rows
from pullbox.services.intervention_retention import review_days
from pullbox.ui.formatters import format_issue_number
from pullbox.ui.history_identity import history_match, issue_captions
from pullbox.ui.intervention_filter_helpers import (
    INTERVENTION_REASON_LABELS,
    RESOLUTION_OUTCOMES,
    build_intervention_item_meta,
    get_intervention_history_order_by,
    intervention_lane_clause,
    intervention_outcome_label,
    intervention_protocol_clause,
    intervention_resolution_expr,
    intervention_review_reason_clause,
    intervention_source_expr,
    normalize_intervention_confidence_filter,
    normalize_intervention_history_sort,
    normalize_intervention_outcome_filter,
    normalize_intervention_protocol_filter,
    normalize_intervention_reason_filter,
    normalize_intervention_tab,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

INTERVENTION_PAGE_SIZE = 25


def _review_search(query: str) -> ColumnElement[bool]:
    if scope := re.fullmatch(r"(series|issue|match):([1-9][0-9]{0,17})", query):
        field = {"series": Series.id, "issue": Issue.id, "match": PendingMatch.id}[scope[1]]
        return field == int(scope[2])
    match = history_match(
        query, Series.title, Issue.issue_number, Issue.issue_number_text, PendingMatch.release_title
    )
    if "#" not in query:
        return or_(match, intervention_source_expr().ilike(f"%{escape_like(query)}%", escape="\\"))
    return match


def _legacy_comparison(pm: PendingMatch, edition: str = "") -> dict[str, dict[str, str]]:
    """Older rows lack a search target. Use only already-loaded, clearly labeled values."""
    issue = pm.issue
    details = pm.match_details or {}
    number = details.get("parsed_issue")
    if isinstance(number, (float, int)):
        number = format_issue_number(number)
    return {
        "series": {"expected": issue.series.title, "detected": details.get("parsed_series") or ""},
        "issue": {
            "expected": "#" + format_issue_number(issue.issue_number, issue.issue_number_text),
            "detected": "#" + str(number).lstrip("#") if number else "",
        },
        "year": {
            "expected": str(issue.series.year_start or ""),
            "detected": str(details.get("parsed_year") or ""),
        },
        "type": {
            "expected": edition or PUBLICATION_LABELS.get(issue.issue_type, ""),
            "detected": PUBLICATION_LABELS.get(str(details.get("parsed_type")), ""),
        },
    }


async def load_intervention_source_options(
    session: AsyncSession,
    *,
    status_filter: PendingMatchStatus,
    current_source: str | None,
) -> list[tuple[str, str]]:
    """Return distinct source options for the intervention toolbar."""
    source_expr = intervention_source_expr()
    result = await session.execute(
        select(source_expr)
        .select_from(PendingMatch)
        .outerjoin(IndexerConfig, PendingMatch.indexer_id == IndexerConfig.id)
        .where(PendingMatch.status == status_filter)
        .distinct()
        .order_by(source_expr.asc())
    )

    options: list[tuple[str, str]] = [("", "All Sources")]
    seen_sources: set[str] = set()
    for source_value in result.scalars().all():
        normalized_value = str(source_value or "Unknown").strip() or "Unknown"
        if normalized_value in seen_sources:
            continue
        seen_sources.add(normalized_value)
        options.append((normalized_value, normalized_value))

    if current_source and current_source not in seen_sources:
        options.append((current_source, current_source))

    return options


def build_intervention_queue_filters(
    *,
    reason_filter: str | None = None,
    confidence_filter: str | None = None,
    protocol_filter: str | None = None,
    search_query: str | None = None,
    lane: str = "review",
) -> tuple[list[ColumnElement[bool]], str, str, str, str]:
    """Build normalized queue filters for intervention queue queries."""
    normalized_reason = normalize_intervention_reason_filter(reason_filter)
    normalized_confidence = normalize_intervention_confidence_filter(confidence_filter)
    normalized_protocol = normalize_intervention_protocol_filter(protocol_filter)
    normalized_search = (search_query or "").strip()
    filters: list[ColumnElement[bool]] = [
        PendingMatch.status == PendingMatchStatus.PENDING,
        intervention_lane_clause(lane),
    ]
    if normalized_reason:
        filters.append(intervention_review_reason_clause(normalized_reason))
    if normalized_confidence:
        filters.append(PendingMatch.confidence == normalized_confidence)
    if normalized_protocol:
        filters.append(intervention_protocol_clause(normalized_protocol))
    if normalized_search:
        filters.append(_review_search(normalized_search))

    return (
        filters,
        normalized_reason,
        normalized_confidence,
        normalized_protocol,
        normalized_search,
    )


async def load_intervention_queue_context(
    session: AsyncSession,
    *,
    reason_filter: str | None = None,
    confidence_filter: str | None = None,
    protocol_filter: str | None = None,
    search_query: str | None = None,
    requested_page: int = 1,
    lane: str = "review",
) -> dict[str, object]:
    """Load queue-only intervention context for actionable pending matches."""
    (
        filters,
        normalized_reason,
        normalized_confidence,
        normalized_protocol,
        normalized_search,
    ) = build_intervention_queue_filters(
        reason_filter=reason_filter,
        confidence_filter=confidence_filter,
        protocol_filter=protocol_filter,
        search_query=search_query,
        lane=lane,
    )

    summary_result = await session.execute(
        select(PendingMatch.confidence, func.count(PendingMatch.id))
        .where(PendingMatch.status == PendingMatchStatus.PENDING, intervention_lane_clause(lane))
        .group_by(PendingMatch.confidence)
    )
    confidence_counts = {
        (confidence_value or "").lower(): count for confidence_value, count in summary_result.all()
    }
    pending_count = sum(confidence_counts.values())

    filtered_count: int = (
        await session.execute(
            select(func.count(PendingMatch.id))
            .select_from(PendingMatch)
            .join(Issue, PendingMatch.issue_id == Issue.id)
            .join(Series, Issue.series_id == Series.id)
            .outerjoin(IndexerConfig, PendingMatch.indexer_id == IndexerConfig.id)
            .where(*filters)
        )
    ).scalar_one()

    total_pages = max(1, (filtered_count + INTERVENTION_PAGE_SIZE - 1) // INTERVENTION_PAGE_SIZE)
    page = min(max(1, requested_page), total_pages)

    pending_result = await session.execute(
        select(PendingMatch)
        .join(Issue, PendingMatch.issue_id == Issue.id)
        .join(Series, Issue.series_id == Series.id)
        .outerjoin(IndexerConfig, PendingMatch.indexer_id == IndexerConfig.id)
        .options(
            joinedload(PendingMatch.issue).joinedload(Issue.series),
            joinedload(PendingMatch.indexer),
        )
        .where(*filters)
        .order_by(PendingMatch.updated_at.desc(), PendingMatch.id.desc())
        .offset((page - 1) * INTERVENTION_PAGE_SIZE)
        .limit(INTERVENTION_PAGE_SIZE)
    )
    pending_matches = list(pending_result.unique().scalars().all())
    captions = await issue_captions(session, [pm.issue for pm in pending_matches])
    item_meta = {
        pending_match.id: build_intervention_item_meta(pending_match)
        for pending_match in pending_matches
    }
    days = await review_days(session) if lane == "review" and pending_matches else 0
    if lane == "recovery":
        for row_id in await legacy_pack_review_rows(session, pending_matches):
            item_meta[row_id].update(
                pack_recovery=True,
                metadata_recovery=False,
                recovery_summary="Recheck the retained pack; no new download is needed",
            )
    else:
        for pm in pending_matches:
            saved = (pm.match_details or {}).get("comparison")
            item_meta[pm.id]["comparison"] = saved or _legacy_comparison(
                pm, captions.get(pm.issue_id, "")
            )
            item_meta[pm.id]["legacy_comparison"] = not saved

    return {
        "tab": "queue",
        "lane": lane,
        "pending_count": pending_count,
        "pending_matches": pending_matches,
        "review_deadlines": {
            pm.id: pm.created_at + timedelta(days=days)
            for pm in pending_matches
            if days > 0 and (pm.match_details or {}).get("submission_hold") is None
        },
        "issue_captions": captions,
        "intervention_item_meta": item_meta,
        "filtered_count": filtered_count,
        "visible_count": len(pending_matches),
        "page": page,
        "page_size": INTERVENTION_PAGE_SIZE,
        "total_pages": total_pages,
        "has_filters": bool(
            normalized_reason or normalized_confidence or normalized_protocol or normalized_search
        ),
        "reason_filter": normalized_reason,
        "confidence_filter": normalized_confidence,
        "protocol_filter": normalized_protocol,
        "search_query": normalized_search,
        "review_reason_options": [
            ("", "All Reasons"),
            ("fuzzy_series", INTERVENTION_REASON_LABELS["fuzzy_series"]),
            ("issue_mismatch", INTERVENTION_REASON_LABELS["issue_mismatch"]),
            ("year_mismatch", INTERVENTION_REASON_LABELS["year_mismatch"]),
            ("type_mismatch", INTERVENTION_REASON_LABELS["type_mismatch"]),
            ("size_warning", INTERVENTION_REASON_LABELS["size_warning"]),
        ],
        "protocol_options": [
            ("", "All Protocols"),
            ("usenet", "Usenet"),
            ("torrent", "Torrent"),
            ("direct", "Direct"),
            ("dc", "Direct Connect"),
        ],
        "high_count": confidence_counts.get("high", 0),
        "medium_count": confidence_counts.get("medium", 0),
        "low_count": confidence_counts.get("low", 0),
    }


async def load_intervention_history_context(
    session: AsyncSession,
    *,
    outcome_filter: str | None = None,
    confidence_filter: str | None = None,
    protocol_filter: str | None = None,
    search_query: str | None = None,
    sort: str | None = None,
    requested_page: int = 1,
) -> dict[str, object]:
    """Load history-only intervention context for resolved review items."""
    normalized_outcome = normalize_intervention_outcome_filter(outcome_filter)
    normalized_confidence = normalize_intervention_confidence_filter(confidence_filter)
    normalized_protocol = normalize_intervention_protocol_filter(protocol_filter)
    normalized_search = (search_query or "").strip()
    normalized_sort = normalize_intervention_history_sort(sort)
    resolution = intervention_resolution_expr()
    filters: list[ColumnElement[bool]] = [PendingMatch.status != PendingMatchStatus.PENDING]
    if normalized_outcome in RESOLUTION_OUTCOMES:
        filters.append(resolution == normalized_outcome)
    elif normalized_outcome:
        filters.append(PendingMatch.status == PendingMatchStatus(normalized_outcome))
        filters.append(func.coalesce(resolution, "").not_in(list(RESOLUTION_OUTCOMES)))
    if normalized_confidence:
        filters.append(PendingMatch.confidence == normalized_confidence)
    if normalized_protocol:
        filters.append(intervention_protocol_clause(normalized_protocol))
    if normalized_search:
        filters.append(_review_search(normalized_search))

    summary_result = await session.execute(
        select(PendingMatch.status, resolution.label("resolution"), func.count(PendingMatch.id))
        .select_from(PendingMatch)
        .join(Issue, PendingMatch.issue_id == Issue.id)
        .join(Series, Issue.series_id == Series.id)
        .outerjoin(IndexerConfig, PendingMatch.indexer_id == IndexerConfig.id)
        .where(*filters)
        .group_by(PendingMatch.status, "resolution")
    )
    outcomes: dict[str, int] = {}
    status_counts: dict[str, int] = {}
    for status, reason, count in summary_result:
        label = RESOLUTION_OUTCOMES.get(str(reason), intervention_outcome_label(status))
        outcomes[label] = outcomes.get(label, 0) + count
        if reason not in RESOLUTION_OUTCOMES:
            status_counts[status] = status_counts.get(status, 0) + count
    filtered_count = sum(outcomes.values())

    total_pages = max(1, (filtered_count + INTERVENTION_PAGE_SIZE - 1) // INTERVENTION_PAGE_SIZE)
    page = min(max(1, requested_page), total_pages)

    history_result = await session.execute(
        select(PendingMatch)
        .join(Issue, PendingMatch.issue_id == Issue.id)
        .join(Series, Issue.series_id == Series.id)
        .outerjoin(IndexerConfig, PendingMatch.indexer_id == IndexerConfig.id)
        .options(
            joinedload(PendingMatch.issue).joinedload(Issue.series),
            joinedload(PendingMatch.indexer),
        )
        .where(*filters)
        .order_by(*get_intervention_history_order_by(normalized_sort))
        .offset((page - 1) * INTERVENTION_PAGE_SIZE)
        .limit(INTERVENTION_PAGE_SIZE)
    )
    history_items = list(history_result.unique().scalars().all())
    item_meta = {
        pending_match.id: build_intervention_item_meta(pending_match)
        for pending_match in history_items
    }

    return {
        "tab": "history",
        "history_total": filtered_count,
        "history_items": history_items,
        "history_outcomes": sorted(outcomes.items()),
        "issue_captions": await issue_captions(session, [pm.issue for pm in history_items]),
        "intervention_item_meta": item_meta,
        "page": page,
        "page_size": INTERVENTION_PAGE_SIZE,
        "total_pages": total_pages,
        "has_filters": bool(
            normalized_outcome or normalized_confidence or normalized_protocol or normalized_search
        ),
        "outcome_filter": normalized_outcome,
        "confidence_filter": normalized_confidence,
        "protocol_filter": normalized_protocol,
        "search_query": normalized_search,
        "sort": normalized_sort,
        "history_approved_count": status_counts.get("approved", 0),
        "history_rejected_count": status_counts.get("rejected", 0),
        "history_expired_count": status_counts.get("expired", 0),
        "outcome_options": [
            ("", "All Outcomes"),
            ("approved", "Approved"),
            ("rejected", "Rejected"),
            *RESOLUTION_OUTCOMES.items(),
            ("expired", "Expired"),
        ],
        "protocol_options": [
            ("", "All Protocols"),
            ("usenet", "Usenet"),
            ("torrent", "Torrent"),
            ("direct", "Direct"),
            ("dc", "Direct Connect"),
        ],
    }


async def _rejections(session: AsyncSession, search: str, page: int) -> dict[str, object]:
    row = InterventionDecision
    query = select(row).join(row.issue).join(Issue.series).where(row.title_key.is_not(None))
    if search:
        query = query.where(
            history_match(
                search,
                Series.title,
                Issue.issue_number,
                Issue.issue_number_text,
                func.coalesce(row.release_title, ""),
            )
        )
    total = await session.scalar(select(func.count()).select_from(query.subquery())) or 0
    pages = max(1, (total + INTERVENTION_PAGE_SIZE - 1) // INTERVENTION_PAGE_SIZE)
    page = min(max(page, 1), pages)
    decisions = list(
        await session.scalars(
            query.options(joinedload(row.issue).joinedload(Issue.series))
            .order_by(row.created_at.desc(), row.id.desc())
            .limit(INTERVENTION_PAGE_SIZE)
            .offset((page - 1) * INTERVENTION_PAGE_SIZE)
        )
    )
    return {
        "rejections": decisions,
        "rejection_count": total,
        "total_pages": pages,
        "page": page,
        "search_query": search,
        "issue_captions": await issue_captions(session, [item.issue for item in decisions]),
    }


async def load_intervention_context(
    session: AsyncSession,
    *,
    tab: str | None = None,
    reason_filter: str | None = None,
    outcome_filter: str | None = None,
    confidence_filter: str | None = None,
    protocol_filter: str | None = None,
    search_query: str | None = None,
    sort: str | None = None,
    requested_page: int = 1,
) -> dict[str, object]:
    """Load the intervention workspace context for queue or history."""
    normalized_tab = normalize_intervention_tab(tab)
    queue_lane = "recovery" if normalized_tab == "recovery" else "review"

    summary_result = await session.execute(
        select(PendingMatch.confidence, func.count(PendingMatch.id))
        .where(
            PendingMatch.status == PendingMatchStatus.PENDING,
            intervention_lane_clause(queue_lane),
        )
        .group_by(PendingMatch.confidence)
    )
    confidence_counts = {
        (confidence_value or "").lower(): count for confidence_value, count in summary_result.all()
    }
    active_pending_count = sum(confidence_counts.values())
    match_review_count: int = (
        await session.execute(
            select(func.count(PendingMatch.id)).where(
                PendingMatch.status == PendingMatchStatus.PENDING,
                intervention_lane_clause("review"),
            )
        )
    ).scalar_one()
    recovery_count: int = (
        await session.execute(
            select(func.count(PendingMatch.id)).where(
                PendingMatch.status == PendingMatchStatus.PENDING,
                intervention_lane_clause("recovery"),
            )
        )
    ).scalar_one()
    pending_count = match_review_count + recovery_count
    history_total: int = (
        await session.execute(
            select(func.count(PendingMatch.id)).where(
                PendingMatch.status != PendingMatchStatus.PENDING
            )
        )
    ).scalar_one()

    if normalized_tab == "rejections":
        active_context = await _rejections(session, (search_query or "").strip(), requested_page)
    elif normalized_tab == "history":
        active_context = await load_intervention_history_context(
            session,
            outcome_filter=outcome_filter,
            confidence_filter=confidence_filter,
            protocol_filter=protocol_filter,
            search_query=search_query,
            sort=sort,
            requested_page=requested_page,
        )
    else:
        active_context = await load_intervention_queue_context(
            session,
            reason_filter=reason_filter,
            confidence_filter=confidence_filter,
            protocol_filter=protocol_filter,
            search_query=search_query,
            requested_page=requested_page,
            lane=queue_lane,
        )

    active_context["tab"] = normalized_tab

    return {
        "tab": normalized_tab,
        "queue_count": pending_count,
        "history_total": history_total,
        "match_review_count": match_review_count,
        "recovery_count": recovery_count,
        **active_context,
        "pending_count": pending_count,
        "active_pending_count": active_pending_count,
        "high_count": confidence_counts.get("high", 0),
        "medium_count": confidence_counts.get("medium", 0),
        "low_count": confidence_counts.get("low", 0),
    }
