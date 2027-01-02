"""Manual searches may retry one failed source from their own history row."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.models.search_log import SearchLog, SearchType
from pullbox.providers.base import ProviderRegistry
from pullbox.services.history_identity import search_identity
from pullbox.services.search_history import add_dc_snapshot

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.airdcpp_search_coordinator import AirDcppSearchClient
    from pullbox.services.airdcpp_search_types import DcSearchOutcome
    from pullbox.services.search_runtime import SearchRuntime
    from pullbox.services.search_targets import IssueSearchOutcome, IssueSearchTarget


@dataclass(frozen=True, slots=True)
class SourceFailure:
    name: str
    code: str
    retry: str | None


class SourceRetryUnavailableError(ValueError):
    def __init__(self) -> None:
        super().__init__("This source is no longer available for retry. Run a new search.")


def source_failures(
    outcome: IssueSearchOutcome | None, runtime: SearchRuntime | None
) -> tuple[SourceFailure, ...]:
    """Keep one warning per source across all generated queries. Never expose raw errors."""
    if outcome is None or runtime is None:
        return ()
    failures: dict[str, SourceFailure] = {}
    diagnostics = outcome.search_details.get("query_diagnostics")
    for query in diagnostics if isinstance(diagnostics, list) else ():
        for row in query.get("indexers") or []:
            if row.get("status") not in ("failed", "timeout", "skipped"):
                continue
            source = row.get("indexer") or "Indexer"
            key = f"indexer:{row['config_id']}" if "config_id" in row else None
            failures[key or source] = SourceFailure(source, row["status"], key)
    if outcome.direct_outcome:
        providers = {p.provider_identity: p for p in runtime.direct_providers}
        for error in outcome.direct_outcome.failures:
            provider = providers.get(error.provider_identity)
            key = f"direct:{provider.provider_config_id}" if provider and error.retryable else None
            failures[f"direct:{error.provider_identity}"] = SourceFailure(
                error.provider_name, error.code, key
            )
    return tuple(failures.values())


def dc_failures(outcome: DcSearchOutcome) -> tuple[SourceFailure, ...]:
    failed = tuple(
        SourceFailure(c.client_name, c.status.value, f"dc:{c.client_config_id}")
        for c in outcome.client_summaries
        if c.status != "completed"
    )
    if outcome.partial and not failed:
        return (SourceFailure("AirDC++", "partial", None),)
    return failed


async def _failed_source_name(
    session: AsyncSession, issue_id: int, log_id: int | None, source: str | None
) -> str:
    if not log_id or not source:
        raise SourceRetryUnavailableError
    details = await session.scalar(
        select(SearchLog.details).where(
            SearchLog.id == log_id,
            SearchLog.issue_id == issue_id,
            SearchLog.search_type == SearchType.MANUAL,
        )
    )
    name = (details or {}).get("retry_sources", {}).get(source)
    if not isinstance(name, str):
        raise SourceRetryUnavailableError
    return name


async def retry_runtime(
    session: AsyncSession,
    issue_id: int,
    log_id: int | None,
    source: str | None,
    runtime: SearchRuntime | None,
) -> SearchRuntime:
    """Narrow the new runtime without mutating the registry or bypassing source availability."""
    name = await _failed_source_name(session, issue_id, log_id, source)
    if runtime is None:
        raise SourceRetryUnavailableError
    registry = ProviderRegistry()
    for config_id, indexer in runtime.registry.get_indexer_items():
        if source == f"indexer:{config_id}" and name == indexer.name:
            registry.register_indexer(config_id, indexer)
            config = runtime.indexer_configs.get(config_id)
            return replace(
                runtime,
                registry=registry,
                direct_providers=(),
                indexer_configs={config_id: config} if config else {},
            )
    for provider in runtime.direct_providers:
        if source == f"direct:{provider.provider_config_id}" and name == provider.display_name:
            return replace(
                runtime, registry=registry, indexer_configs={}, direct_providers=(provider,)
            )
    raise SourceRetryUnavailableError


async def retry_dc_clients(
    session: AsyncSession,
    issue_id: int,
    log_id: int | None,
    source: str,
    clients: tuple[AirDcppSearchClient, ...],
) -> tuple[AirDcppSearchClient, ...]:
    name = await _failed_source_name(session, issue_id, log_id, source)
    for client in clients:
        if source == f"dc:{client.config_id}" and name == client.client_name:
            return (client,)
    raise SourceRetryUnavailableError


async def record_dc_retry(
    session: AsyncSession, target: IssueSearchTarget, outcome: DcSearchOutcome
) -> int:
    """Log an explicit retry separately. The original stream remains append-once."""
    details = {
        **search_identity(target),
        "run_state": "completed",
        "search_time_ms": outcome.elapsed_ms,
        "source_counts": {},
        "source_warnings": [],
        "results_count": 0,
        "validated_count": 0,
        "rejected_count": 0,
    }
    add_dc_snapshot(details, outcome, manual=True)
    log = SearchLog(
        issue_id=target.issue_id,
        series_title=target.series_title,
        issue_number=target.issue_number,
        search_type=SearchType.MANUAL,
        results_found=details["results_count"],
        results_rejected=details["rejected_count"],
        details=details,
        best_confidence=outcome.matched[0].validation.confidence.value if outcome.matched else None,
    )
    session.add(log)
    await session.flush()
    return log.id
