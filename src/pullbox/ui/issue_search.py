"""Presentation of a manual search snapshot. Providers retain ownership of eligibility."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import uuid4

from sqlalchemy import select

from pullbox.core.release_parser import parse_release_title
from pullbox.models.library import LibraryFile, MatchConfidence
from pullbox.services.search_scoring import match_confidence_rank
from pullbox.services.submission_guard import replacement_identity
from pullbox.ui.formatters import format_issue_number
from pullbox.ui.issue_search_actions import manual_grab_blocked, release_action
from pullbox.ui.table_sorting import RowBinding, SortColumn

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.airdcpp_search_types import DcValidatedCandidate
    from pullbox.services.search_targets import IssueSearchTarget


def return_link(target: IssueSearchTarget, origin: str, query: str) -> tuple[str, str]:
    """Select the destination from the issue, never from a supplied return URL."""
    path, label = {
        "series": (f"/series/{target.series_id}", "Series"),
        "whats-new": ("/whats-new", "What's New"),
        "intervention": ("/intervention", "Intervention"),
        "post-processing": ("/post-processing", "Post-processing"),
    }.get(origin, (f"/issues/{target.issue_id}", "Issue"))
    params = urlencode(
        [
            (k, v)
            for k, v in parse_qsl(query, keep_blank_values=True)
            if k not in {"replacement", "read", "reader"}
        ]
    )
    return path + (
        "?" + params if params else ""
    ) + f"#issue-search-origin-{target.issue_id}", label


async def action_context(session: AsyncSession, target: IssueSearchTarget) -> dict[str, Any]:
    owned = await session.scalar(
        select(LibraryFile.id).where(LibraryFile.issue_id == target.issue_id).limit(1)
    )
    identity = await replacement_identity(session, target.issue_id) if owned else None
    blocked = await manual_grab_blocked(session, target.issue_id)
    if owned and not identity:
        blocked = "Review the existing files on the issue page before replacing a copy."
    return {
        "id": target.issue_id,
        "series_id": target.series_id,
        "series_title": target.series_title,
        "issue_number": target.issue_number,
        "issue_number_text": target.issue_number_text,
        "has_library_file": owned is not None,
        "replacement_identity": identity,
        "grab_blocked": blocked,
    }


@dataclass(frozen=True, slots=True)
class ReleaseRow:
    key: str
    rejected: bool
    title: str
    source: str
    method: str
    confidence: str | None
    size: int | None
    coverage: str
    reason: str | None
    item: dict[str, Any]
    action: dict[str, Any]

    @property
    def sort_values(self) -> dict[str, object]:
        return {c.key: c.binding(self) for c in COLUMNS if c.binding}


COLUMNS: tuple[SortColumn[RowBinding[ReleaseRow]], ...] = (
    SortColumn(
        "confidence",
        "Match",
        kind="rank",
        first="desc",
        binding=lambda r: (
            -match_confidence_rank(r.confidence) if r.confidence in MatchConfidence else None
        ),
    ),
    SortColumn("title", "Release", first="asc", binding=lambda r: r.title.casefold()),
    SortColumn("source", "Source", first="asc", binding=lambda r: r.source.casefold()),
    SortColumn("method", "Method", first="asc", binding=lambda r: r.method.casefold()),
    SortColumn("coverage", "Coverage"),
    SortColumn("quality", "Quality"),
    SortColumn("size", "Size", kind="bytes", align="right", first="desc", binding=lambda r: r.size),
    SortColumn("availability", "Availability", align="right"),
    SortColumn("action", "Action", align="right"),
)


def _key(item: dict[str, Any]) -> str:
    """Never use order, display title or an expiring grant as a content identity."""
    kind = item.get("source_kind", "indexer")
    identity: tuple[object, ...]
    if kind == "dc":
        identity = (item["client_id"], item["tth"], item["size_bytes"])
    elif kind == "direct" and item.get("direct_attempt_id"):
        identity = (item["direct_attempt_id"],)
    elif kind == "indexer" and item.get("download_url"):
        identity = (
            item.get("indexer_id"),
            item["indexer_name"],
            item.get("is_torrent"),
            item["download_url"],
        )
    else:
        return uuid4().hex
    return hashlib.sha256(json.dumps([kind, *identity]).encode()).hexdigest()


def release_row(
    item: dict[str, Any],
    *,
    issue: dict[str, Any],
    rejected: bool,
    release_selection: dict[str, object] | None = None,
    search_log_id: int | None = None,
    token: str | None = None,
) -> ReleaseRow:
    item = dict(item)
    kind = item.get("source_kind", "indexer")
    details = item.get("match_details") or {}
    numbers = list(item.get("coverage") or [])
    if kind == "indexer" and not numbers:
        parsed = parse_release_title(item["title"])
        if parsed and parsed.is_pack:
            item["is_pack"] = True
            if parsed.pack_range:
                numbers = [parsed.pack_range]
    if not numbers and details.get("parsed_issue") is not None and not item.get("is_pack"):
        numbers = [format_issue_number(details["parsed_issue"])]
    pack = len(numbers) > 1 or item.get("is_pack")
    coverage = (
        ("Pack · " if pack else "Issue ") + ", ".join(numbers)
        if numbers
        else ("Pack · unconfirmed" if pack else "Unconfirmed")
    )
    if item.get("info_url"):
        try:
            link = urlsplit(item["info_url"])
            if link.scheme not in ("http", "https") or not link.hostname:
                item["info_url"] = None
        except ValueError:
            item["info_url"] = None
    return ReleaseRow(
        key=_key(item),
        rejected=rejected,
        title=item["title"],
        source=item["indexer_name"],
        method=item["method"],
        confidence=item.get("confidence"),
        size=item.get("size_bytes"),
        coverage=coverage,
        reason=item.get("rejection_reason") or details.get("review_reason"),
        item=item,
        action=release_action(
            item,
            issue=issue,
            search_log_id=search_log_id,
            release_selection=release_selection,
            dc_token=token,
            rejected=rejected,
            coverage=numbers,
        ),
    )


def dc_release(
    candidate: DcValidatedCandidate,
    *,
    issue: dict[str, Any],
    token: str | None,
    rejected: bool,
    release_selection: dict[str, object] | None = None,
    search_log_id: int | None = None,
) -> ReleaseRow:
    vr = candidate.validation
    parsed = vr.parsed
    return release_row(
        {
            "title": candidate.release.title,
            "indexer_name": candidate.release.indexer_name,
            "size_bytes": candidate.release.size_bytes,
            "source_kind": "dc",
            "method": "Direct Connect",
            "client_id": candidate.route.client_config_id,
            "tth": candidate.route.tth,
            "confidence": vr.confidence.value,
            "rejection_reason": vr.rejection_reason,
            "match_details": {
                "review_reason": vr.review_reason,
                "parsed_issue": parsed.issue_number,
                "series_similarity": vr.series_similarity,
                "match_type": vr.match_type,
            },
            "is_pack": parsed.is_pack,
            "coverage": [parsed.pack_range] if parsed.pack_range else [],
            "source_count": candidate.metrics.source_count,
            "free_slots": candidate.metrics.free_slots,
            "total_slots": candidate.metrics.total_slots,
        },
        issue=issue,
        token=token,
        rejected=rejected,
        release_selection=release_selection,
        search_log_id=search_log_id,
    )
