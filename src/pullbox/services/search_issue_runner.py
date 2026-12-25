"""Single-target issue search orchestration."""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from pullbox.models.issue import IssueType
from pullbox.services.release_validator import competing_runs, review_undated_run
from pullbox.services.search_evaluation import (
    DEFAULT_MIN_SCORE,
    build_search_details,
    release_provenance_key,
)
from pullbox.services.search_matching import matching_type
from pullbox.services.search_query_helpers import _dedupe_release_results, query_key
from pullbox.services.search_scoring import (
    DEFAULT_MAX_SIZE_MB,
    DEFAULT_MIN_SIZE_MB,
    series_scoring_options,
)
from pullbox.services.search_targets import IssueSearchOutcome

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Awaitable, Callable

    import structlog
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.indexer import IndexerConfig
    from pullbox.providers.base import ReleaseResult, SearchQuery
    from pullbox.services.direct_search_coordinator import DirectValidatedCandidate
    from pullbox.services.release_validator import ReleaseValidator, ValidationResult
    from pullbox.services.search_targets import IssueSearchTarget
    from pullbox.services.search_types import IssueSearchMode, SearchEvalKwargs, ValidatorKwargs

    RunQueryBatchFunc = Callable[
        [list[SearchQuery]],
        Awaitable[list[ReleaseResult]],
    ]
    RunQueryBatchWithProvenanceFunc = Callable[
        [list[SearchQuery]],
        Awaitable[tuple[list[ReleaseResult], dict[str, str], list[dict[str, object]]]],
    ]
    BuildIssueQueriesFunc = Callable[..., list[SearchQuery]]
    BuildFallbackQueriesFunc = Callable[[IssueSearchTarget], list[SearchQuery]]
    SortBySourcePriorityFunc = Callable[
        [list[ReleaseResult], list[str]],
        list[ReleaseResult],
    ]
    FilterResultsFunc = Callable[
        [AsyncSession, list[ReleaseResult]],
        Awaitable[list[ReleaseResult]],
    ]
    SelectBestValidationFunc = Callable[..., ValidationResult | None]
    BuildSearchDetailsFunc = Callable[..., dict[str, object]]
    LogTypeDetectionFunc = Callable[
        [list[ValidationResult], list[ValidationResult], IssueType, str, float],
        None,
    ]


def review_combined_runs(outcome: IssueSearchOutcome) -> IssueSearchOutcome:
    """Recheck run ambiguity after separately validated sources are joined."""
    if matching_type(outcome.target) != IssueType.ISSUE:
        return outcome
    direct, dc = outcome.direct_outcome, outcome.dc_outcome
    evidence = list(outcome.matched)
    if direct:
        for item in direct.matched:
            evidence.extend(v.validation for v in (item, *item.alternate_results))
        evidence.extend(
            v.validation
            for v in direct.rejected
            if v.validation.rejection_code == "direct_issue_year_mismatch"
        )
    if dc:
        evidence.extend(v.validation for v in dc.matched)
    if not outcome.target.multiple_series_runs and not competing_runs(
        evidence, outcome.target.series_year
    ):
        return outcome

    def check_direct(item: DirectValidatedCandidate) -> DirectValidatedCandidate:
        return replace(
            item,
            validation=review_undated_run(item.validation),
            alternate_results=tuple(check_direct(v) for v in item.alternate_results),
        )

    if direct:
        direct = replace(direct, matched=tuple(check_direct(v) for v in direct.matched))
    if dc:
        dc = replace(
            dc,
            matched=tuple(
                replace(v, validation=review_undated_run(v.validation)) for v in dc.matched
            ),
        )
    matched = [review_undated_run(v) for v in outcome.matched]
    if matched == outcome.matched:
        return replace(outcome, direct_outcome=direct, dc_outcome=dc)

    # Rebuild only the affected diagnostics, preserving query provenance.
    previous = outcome.search_details.get("matched")
    provenance = {
        release_provenance_key(hit.release): row["query"]
        for hit, row in zip(matched, previous if isinstance(previous, list) else [], strict=False)
        if isinstance(row, dict) and "query" in row
    }
    matched.sort(key=lambda hit: bool(hit.review_reason))
    refreshed = build_search_details(matched, [], query_provenance=provenance)
    details = outcome.search_details.copy()
    for key in ("best_match", "matched", "confidence_breakdown"):
        details[key] = refreshed[key]

    # Invalidate the indexer-only winner so unified ranking scores it again.
    return replace(
        outcome,
        matched=matched,
        search_details=details,
        best_validation=None,
        best_release=None,
        direct_outcome=direct,
        dc_outcome=dc,
    )


@dataclass
class SearchAttempts:
    """One target's query history, scoped to one manual or automated search."""

    terms: set[str] = field(default_factory=set)
    results: list[ReleaseResult] = field(default_factory=list)
    provenance: dict[str, str] = field(default_factory=dict)
    diagnostics: list[dict[str, object]] = field(default_factory=list)
    passes: int = 0

    def untried(self, queries: list[SearchQuery]) -> list[SearchQuery]:
        fresh = []
        for query in queries:
            key = query_key(query)
            if key and key not in self.terms:
                fresh.append(query)
                self.terms.add(key)
        return fresh


async def search_issue_target(
    session: AsyncSession,
    target: IssueSearchTarget,
    *,
    mode: IssueSearchMode = "deep",
    indexer_configs: dict[int, IndexerConfig] | None = None,
    eval_kwargs: SearchEvalKwargs | None = None,
    validator_kwargs: ValidatorKwargs | None = None,
    source_priority: list[str] | None = None,
    auto_fallback: bool = False,
    force_generic: bool = False,
    attempts: SearchAttempts | None = None,
    raw_results_override: list[ReleaseResult] | None = None,
    query_count_override: int | None = None,
    used_fallback_override: bool = False,
    build_issue_queries_func: BuildIssueQueriesFunc,
    build_fallback_queries_func: BuildFallbackQueriesFunc,
    run_query_batch_func: Callable[..., Awaitable[list[ReleaseResult]]],
    sort_by_source_priority_func: SortBySourcePriorityFunc,
    filter_results_func: FilterResultsFunc,
    validator_factory: type[ReleaseValidator],
    select_best_validation_func: SelectBestValidationFunc,
    build_search_details_func: BuildSearchDetailsFunc,
    log_type_detection_func: LogTypeDetectionFunc,
    log: structlog.stdlib.BoundLogger,
    session_lock: asyncio.Lock | None = None,
    run_query_batch_with_provenance_func: Callable[
        ...,
        Awaitable[tuple[list[ReleaseResult], dict[str, str], list[dict[str, object]]]],
    ]
    | None = None,
) -> IssueSearchOutcome:
    """Run the shared issue-search pipeline for one target."""
    started_at = time.monotonic()
    resolved_eval_kwargs = series_scoring_options(eval_kwargs or {}, target.language)
    resolved_validator_kwargs: ValidatorKwargs = validator_kwargs or {}

    history = attempts if attempts is not None else SearchAttempts()
    validator = validator_factory(**resolved_validator_kwargs)
    kind = matching_type(target)

    def size_rank(size: int | None) -> int:
        return validator.size_rank(kind, size)

    async def collect(queries: list[SearchQuery]) -> bool:
        fresh = history.untried(queries)
        if not fresh:
            return False
        if run_query_batch_with_provenance_func is not None:
            rows, provenance, diagnostics = await run_query_batch_with_provenance_func(
                fresh, indexer_configs=indexer_configs, size_rank=size_rank
            )
            for key, label in provenance.items():
                history.provenance.setdefault(key, label)
            history.diagnostics.extend(diagnostics)
        else:
            rows = await run_query_batch_func(
                fresh, indexer_configs=indexer_configs, size_rank=size_rank
            )
        # The batch already merged its own releases. Only merge across passes.
        if rows:
            history.results = (
                _dedupe_release_results([*history.results, *rows], size_rank=size_rank)
                if history.results
                else rows
            )
        history.passes += 1
        return True

    def validate(
        rows: list[ReleaseResult], *, generic: bool
    ) -> tuple[list[ValidationResult], list[ValidationResult]]:
        return validator.validate_all_results(
            rows,
            target=target,
            generic_fallback=generic,
            wanted_series=target.series_title,
            wanted_issue=target.issue_number,
            wanted_issue_number_text=target.effective_issue_number_text,
            wanted_year=target.search_year,
            year_context=target.year_context,
            wanted_issue_type=target.issue_type,
            alternate_names=target.alternate_names,
            wanted_issue_title=target.issue_title,
            wanted_series_issue_count=target.series_issue_count,
        )

    def ordered(rows: list[ReleaseResult]) -> list[ReleaseResult]:
        return sort_by_source_priority_func(rows, source_priority) if source_priority else rows

    checked = None
    if raw_results_override is not None:
        raw_results = ordered(raw_results_override)
        query_count = 1 if query_count_override is None else query_count_override
        used_fallback = used_fallback_override
    else:
        await collect(build_issue_queries_func(target, mode=mode, force_generic=force_generic))
        raw_results = ordered(history.results)
        used_fallback = False
        if mode == "deep" and auto_fallback and not force_generic:
            fallback = build_fallback_queries_func(target)
            # Decide before opening a blocklist read transaction across provider I/O.
            # Never widen a search merely because the user blocklisted a match.
            if any(query_key(q) not in history.terms for q in fallback):
                if raw_results:
                    checked = validate(raw_results, generic=False)
                if checked is None or not checked[0]:
                    used_fallback = await collect(fallback)
                    raw_results = ordered(history.results)
                    checked = None
        query_count = len(history.terms)

    if session_lock is None:
        filtered_results = await filter_results_func(session, raw_results)
    else:
        async with session_lock:
            filtered_results = await filter_results_func(session, raw_results)

    if checked is not None and filtered_results == raw_results:
        matched, rejected = checked
    else:
        matched, rejected = validate(filtered_results, generic=used_fallback or force_generic)
    log_type_detection_func(
        matched,
        rejected,
        target.issue_type,
        target.series_title,
        target.issue_number,
    )

    best_validation = select_best_validation_func(
        matched,
        min_score=resolved_eval_kwargs.get("min_score", DEFAULT_MIN_SCORE),
        confidence_blend=resolved_eval_kwargs.get("confidence_blend", 0.40),
        min_size_mb=resolved_eval_kwargs.get("min_size_mb", DEFAULT_MIN_SIZE_MB),
        max_size_mb=resolved_eval_kwargs.get("max_size_mb", DEFAULT_MAX_SIZE_MB),
        preferred_format=resolved_eval_kwargs.get("preferred_format"),
        seeder_tiers=resolved_eval_kwargs.get("seeder_tiers"),
        score_weights=resolved_eval_kwargs.get("score_weights"),
        grabs_weight=resolved_eval_kwargs.get("grabs_weight", 0),
        pack_penalty=resolved_eval_kwargs.get("pack_penalty", -20),
        max_file_count=resolved_eval_kwargs.get("max_file_count", 5),
        preferred_language=resolved_eval_kwargs.get("preferred_language", "en"),
        digital_bonus=resolved_eval_kwargs.get("digital_bonus", 10),
        source_priority=source_priority,
    )
    best_release = best_validation.release if best_validation is not None else None

    elapsed_ms = int((time.monotonic() - started_at) * 1000)
    search_details = build_search_details_func(
        matched,
        rejected,
        search_time_ms=elapsed_ms,
        search_passes=max(1, history.passes),
        query_provenance=history.provenance,
        query_diagnostics=history.diagnostics.copy(),
    )
    search_details["results_count"] = len(raw_results)
    search_details["filtered_results_count"] = len(filtered_results)
    search_details["query_count"] = query_count
    search_details["search_mode"] = mode
    search_details["used_fallback"] = used_fallback

    log.info(
        "issue_search_complete",
        issue_id=target.issue_id,
        series_id=target.series_id,
        mode=mode,
        query_count=query_count,
        raw_results=len(raw_results),
        filtered_results=len(filtered_results),
        matched=len(matched),
        rejected=len(rejected),
        used_fallback=used_fallback,
        elapsed_ms=elapsed_ms,
        best_match=search_details.get("best_match"),
        top_rejected=search_details.get("top_rejected", []),
        confidence_breakdown=search_details.get("confidence_breakdown", {}),
        slow_indexers=search_details.get("slow_indexers", []),
    )

    return IssueSearchOutcome(
        target=target,
        mode=mode,
        query_count=query_count,
        raw_results=raw_results,
        filtered_results=filtered_results,
        matched=matched,
        rejected=rejected,
        best_release=best_release,
        best_validation=best_validation,
        search_details=search_details,
        elapsed_ms=elapsed_ms,
        used_fallback=used_fallback,
    )
