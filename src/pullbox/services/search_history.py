"""Search history snapshots. Never retain client routes or transport exceptions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import select, update

from pullbox.models.search_log import SearchLog, SearchType

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.airdcpp_search_types import DcSearchOutcome
    from pullbox.services.search_acquisition_router import SearchAcquisitionRoutingResult
    from pullbox.services.search_targets import IssueSearchOutcome


def source_warnings(details: dict[str, Any]) -> list[dict[str, str]]:
    """Use provider status codes, including older history without a source summary."""
    if "source_warnings" in details:
        return list(details["source_warnings"])
    warnings: list[dict[str, str]] = []

    def add(kind: str, name: str, code: str) -> None:
        item = {"kind": kind, "source": name, "code": code}
        if len(warnings) < 32 and item not in warnings:
            warnings.append(item)

    for query in details.get("query_diagnostics") or []:
        for row in query.get("indexers") or []:
            if row.get("status") in ("failed", "skipped", "timeout"):
                add("indexer", row.get("indexer") or "Indexer", row["status"])
    direct = details.get("direct_search") or {}
    for failure in direct.get("failures") or details.get("direct_provider_failures") or []:
        add(
            "direct",
            failure.get("provider_name") or failure.get("provider") or "Direct",
            failure.get("code") or "failed",
        )
    if details.get("dc_partial"):
        add("dc", "AirDC++", "partial")
    return warnings


def safe_queries(details: dict[str, Any]) -> list[dict[str, Any]]:
    # Keep transport errors and internal retry IDs out of the public diagnostics.
    return [
        {
            **query,
            "indexers": [
                {k: v for k, v in row.items() if k not in ("error", "config_id")}
                for row in query.get("indexers") or []
            ],
        }
        for query in details.get("query_diagnostics") or []
    ]


def history_snapshot(
    outcome: IssueSearchOutcome,
    *,
    routed: SearchAcquisitionRoutingResult | None = None,
    other_pass: IssueSearchOutcome | None = None,
) -> dict[str, Any]:
    """Capture validated primary candidates, not mirrors or transport retries."""
    details = dict(outcome.search_details)
    passes = [outcome] if other_pass is None else [outcome, other_pass]
    details["query_diagnostics"] = [
        q for search in passes for q in safe_queries(search.search_details)
    ]
    counts = {
        "indexer": {
            "found": sum(len(s.raw_results) for s in passes),
            "matched": sum(len(s.matched) for s in passes),
            "rejected": sum(len(s.rejected) for s in passes),
        }
    }
    details["source_counts"] = counts
    # The fallback can win on indexer evidence. Direct and DC run once per
    # issue and can be attached to either or both passes.
    direct = outcome.direct_outcome or (other_pass.direct_outcome if other_pass else None)
    dc = outcome.dc_outcome or (other_pass.dc_outcome if other_pass else None)
    if direct is not None:
        if other_pass and "direct_search" in other_pass.search_details:
            details.setdefault("direct_search", other_pass.search_details["direct_search"])
        counts["direct"] = {
            "found": len(direct.matched) + len(direct.rejected),
            "matched": len(direct.matched),
            "rejected": len(direct.rejected),
        }
        details["direct_providers_searched"] = direct.providers_searched
        if direct.failures:
            details["direct_provider_failures"] = [
                {"provider": f.provider_identity, "code": f.code, "retryable": f.retryable}
                for f in direct.failures
            ]
    details["direct_results_count"] = counts.get("direct", {}).get("found", 0)
    details["results_count"] = sum(c["found"] for c in counts.values())
    details["validated_count"] = sum(c["matched"] for c in counts.values())
    details["rejected_count"] = sum(c["rejected"] for c in counts.values())
    details["source_warnings"] = source_warnings(details)
    if dc is not None:
        add_dc_snapshot(details, dc)
    if routed is not None:
        if routed.source_kind:
            details["acquisition_method"] = routed.source_kind
        if type(routed.pending_match_id) is int:
            details["pending_match_id"] = routed.pending_match_id
        if routed.notices:
            details["notices"] = list(routed.notices)
        if routed.best_match:
            set_best(details, routed.best_match)
    return details


def set_best(details: dict[str, Any], best: dict[str, object]) -> None:
    """Retain parsed fields only when they describe this exact indexer result."""
    old = details.get("best_match") or {}
    if best["source_kind"] == "indexer" and all(
        old.get(k) == best.get(k) for k in ("title", "indexer", "size_bytes")
    ):
        best = {**old, **best}
    details["best_match"] = best


def add_dc_snapshot(details: dict[str, Any], dc: DcSearchOutcome, *, manual: bool = False) -> None:
    matched, rejected = len(dc.matched), len(dc.rejected)
    details["source_counts"]["dc"] = {
        "found": matched + rejected,
        "matched": matched,
        "rejected": rejected,
    }
    details["results_count"] += matched + rejected
    details["validated_count"] += matched
    details["rejected_count"] += rejected
    details.update(
        dc_results_count=matched + rejected,
        dc_raw_count=dc.raw_count,
        dc_dropped_count=dc.dropped_count,
        dc_partial=dc.partial,
        dc_elapsed_ms=dc.elapsed_ms,
    )
    warnings = [w for w in details["source_warnings"] if w["kind"] != "dc"]
    problems = [
        {"kind": "dc", "source": c.client_name, "code": c.status.value}
        for c in dc.client_summaries
        if c.status != "completed"
    ]
    if dc.partial and not problems:
        problems.append({"kind": "dc", "source": "AirDC++", "code": "partial"})
    if manual and problems:
        details["retry_sources"] = {
            **details.get("retry_sources", {}),
            **{
                f"dc:{c.client_config_id}": c.client_name
                for c in dc.client_summaries
                if c.status != "completed"
            },
        }
    details["source_warnings"] = warnings + problems
    if not details.get("best_match") and dc.matched:
        first = dc.matched[0]
        set_best(
            details,
            {
                "source_kind": "dc",
                "title": first.release.title,
                "indexer": first.release.indexer_name,
                "confidence": first.validation.confidence.value,
                "size_bytes": first.release.size_bytes,
            },
        )


async def record_dc_stream(
    session: AsyncSession, issue_id: int, log_id: int | None, dc: DcSearchOutcome
) -> int | None:
    """Append this modal's delayed results once, even if the stream reconnects."""
    if not log_id:
        return None
    scope = (
        SearchLog.id == log_id,
        SearchLog.issue_id == issue_id,
        SearchLog.search_type == SearchType.MANUAL,
        SearchLog.details["dc_results_count"].as_integer().is_(None),
    )
    log = await session.scalar(select(SearchLog).where(*scope))
    if not log or "source_counts" not in log.details:
        return None
    details = {
        **log.details,
        "source_counts": dict(log.details["source_counts"]),
        "results_count": log.results_found,
        "rejected_count": log.results_rejected,
    }
    details.setdefault("source_warnings", source_warnings(details))
    add_dc_snapshot(details, dc, manual=True)
    best = details.get("best_match") or {}
    return await session.scalar(
        update(SearchLog)
        .where(*scope)
        .values(
            results_found=details["results_count"],
            results_rejected=details["rejected_count"],
            best_confidence=best.get("confidence") or log.best_confidence,
            details=details,
        )
        .returning(SearchLog.id)
        .execution_options(synchronize_session=False)
    )
