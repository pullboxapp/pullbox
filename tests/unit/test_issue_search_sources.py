"""A deliberate retry can contact only the failed source in this manual search."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from pullbox.api.v1 import issues
from pullbox.models.issue import Issue
from pullbox.models.search_log import SearchLog
from pullbox.models.series import Series
from pullbox.providers.base import ProviderRegistry
from pullbox.services.airdcpp_search_types import (
    DcClientSearchStatus,
    DcClientSearchSummary,
    DcSearchOutcome,
)
from pullbox.services.direct_search_coordinator import (
    DirectSearchFailure,
    DirectSearchOutcome,
    DirectSearchProvider,
)
from pullbox.services.issue_search_sources import (
    SourceRetryUnavailableError,
    dc_failures,
    record_dc_retry,
    retry_dc_clients,
    source_failures,
)
from pullbox.services.search_history import history_snapshot, record_dc_stream
from pullbox.services.search_runtime import SearchRuntime

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.search_service import IssueSearchTarget, SearchService


@pytest.fixture
async def search_issue(db_session: AsyncSession) -> int:
    series = Series(title="Gotham Archives", sort_title="gotham archives", comicvine_id=304)
    db_session.add(series)
    await db_session.flush()
    issue = Issue(series_id=series.id, issue_number=12.0, comicvine_id=305)
    db_session.add(issue)
    await db_session.commit()
    return issue.id


def _runtime(registry: ProviderRegistry, *providers: DirectSearchProvider) -> SearchRuntime:
    return SearchRuntime(
        registry=registry,
        indexer_configs={},
        source_priority=None,
        eval_kwargs={},
        validator_kwargs={},
        type_thresholds={},
        failure_threshold=3,
        direct_providers=providers,
    )


async def test_manual_retry_keeps_one_failed_indexer_even_with_equal_names(
    db_session: AsyncSession, search_issue: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = ProviderRegistry()
    healthy = SimpleNamespace(name="Atlas", search=AsyncMock(return_value=[]))
    failing = SimpleNamespace(
        name="Atlas", search=AsyncMock(side_effect=TimeoutError("private url"))
    )
    registry.register_indexer(8, healthy)
    registry.register_indexer(9, failing)
    monkeypatch.setattr(issues, "build_search_runtime", AsyncMock(return_value=_runtime(registry)))
    bundle = await issues._run_issue_search(
        db_session, search_issue, include_download_clients=False
    )
    original = await issues._record_manual_search(db_session, bundle)
    assert failing.search.await_count > 0 and healthy.search.await_count > 0
    assert "private url" not in str(original.details)
    failing.search.reset_mock()
    healthy.search.reset_mock()
    failing.search.side_effect = None
    failing.search.return_value = []

    retry = await issues._run_issue_search(
        db_session,
        search_issue,
        include_download_clients=False,
        retry_source="indexer:9",
        retry_log_id=original.id,
    )
    assert failing.search.await_count > 0
    healthy.search.assert_not_awaited()
    assert [i for i, _ in registry.get_indexer_items()] == [8, 9]
    next_log = await issues._record_manual_search(db_session, retry)
    assert next_log.id != original.id
    assert next_log.details["source_warnings"] == []
    assert original.details["source_warnings"] == [
        {"kind": "indexer", "source": "Atlas", "code": "failed"}
    ]
    [failure] = source_failures(bundle.outcome, bundle.runtime)
    assert (failure.name, failure.code, failure.retry) == ("Atlas", "failed", "indexer:9")
    failing.search.reset_mock()
    for source, log_id in [
        ("indexer:8", original.id),
        ("indexer:9", next_log.id),
        ("indexer:9", None),
        ("dc:9", original.id),
        (None, original.id),
    ]:
        with pytest.raises(HTTPException) as exc:
            await issues._run_issue_search(
                db_session,
                search_issue,
                include_download_clients=False,
                retry_source=source,
                retry_log_id=log_id,
            )
        assert exc.value.status_code == 409
    healthy.search.assert_not_awaited()
    failing.search.assert_not_awaited()


async def test_retry_direct_only_retries_provider_marked_retryable(
    db_session: AsyncSession, search_issue: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = DirectSearchProvider(5, "one", "Archive", "https://one.invalid", "local")
    other = replace(provider, provider_config_id=6, provider_identity="two", display_name="Shelf")
    registry = ProviderRegistry()
    healthy = SimpleNamespace(name="Stream", search=AsyncMock(return_value=[]))
    registry.register_indexer(7, healthy)
    monkeypatch.setattr(
        issues, "build_search_runtime", AsyncMock(return_value=_runtime(registry, provider, other))
    )
    calls = []

    async def direct(
        self: SearchService, target: IssueSearchTarget, **kwargs: object
    ) -> DirectSearchOutcome:
        calls.append(self._direct_providers)
        failures = (
            DirectSearchFailure("one", "Archive", "timeout", True),
            DirectSearchFailure("two", "Shelf", "configuration", False),
        )
        return DirectSearchOutcome(
            (), (), failures if len(calls) == 1 else (), len(self._direct_providers), 10
        )

    monkeypatch.setattr(issues.SearchService, "_search_direct_safely", direct)
    bundle = await issues._run_issue_search(
        db_session, search_issue, include_download_clients=False
    )
    log = await issues._record_manual_search(db_session, bundle)
    healthy.search.reset_mock()
    await issues._run_issue_search(
        db_session,
        search_issue,
        include_download_clients=False,
        retry_source="direct:5",
        retry_log_id=log.id,
    )
    with pytest.raises(HTTPException) as exc:
        await issues._run_issue_search(
            db_session,
            search_issue,
            include_download_clients=False,
            retry_source="direct:6",
            retry_log_id=log.id,
        )
    assert exc.value.status_code == 409
    assert calls == [(provider, other), (provider,)]
    healthy.search.assert_not_awaited()


async def test_automatic_history_does_not_inherit_manual_retry_metadata(
    db_session: AsyncSession, search_issue: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = ProviderRegistry()
    indexer = SimpleNamespace(name="Atlas", search=AsyncMock(side_effect=TimeoutError()))
    registry.register_indexer(9, indexer)
    monkeypatch.setattr(issues, "build_search_runtime", AsyncMock(return_value=_runtime(registry)))
    bundle = await issues._run_issue_search(
        db_session, search_issue, include_download_clients=False
    )
    assert bundle.outcome
    failed = DcClientSearchSummary(9, "airdcpp:9", "Busy", DcClientSearchStatus.FAILED, 0, 0, 0, 32)
    dc = DcSearchOutcome((), (), (failed,), 0, 0, 0, 32, True)
    details = history_snapshot(replace(bundle.outcome, dc_outcome=dc))
    assert "retry_sources" not in details
    assert "config_id" not in details["query_diagnostics"][0]["indexers"][0]
    assert details["source_warnings"] == [
        {"kind": "indexer", "source": "Atlas", "code": "failed"},
        {"kind": "dc", "source": "Busy", "code": "failed"},
    ]


async def test_direct_connect_retry_preserves_first_stream_and_selects_failed_client(
    db_session: AsyncSession, search_issue: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(issues, "build_search_runtime", AsyncMock(return_value=None))
    bundle = await issues._run_issue_search(
        db_session, search_issue, include_download_clients=False
    )
    original = await issues._record_manual_search(db_session, bundle)
    good = DcClientSearchSummary(
        8, "airdcpp:8", "Good", DcClientSearchStatus.COMPLETED, 0, 0, 0, 21
    )
    failed = DcClientSearchSummary(9, "airdcpp:9", "Busy", DcClientSearchStatus.FAILED, 0, 0, 0, 32)
    first = DcSearchOutcome((), (), (good, failed), 0, 0, 0, 32, True)
    assert await record_dc_stream(db_session, search_issue, original.id, first) == original.id
    await db_session.commit()
    [warning] = dc_failures(first)
    assert (warning.name, warning.code, warning.retry) == ("Busy", "failed", "dc:9")
    clients = (
        SimpleNamespace(config_id=8, client_name="Good"),
        SimpleNamespace(config_id=9, client_name="Busy"),
    )
    picked = await retry_dc_clients(db_session, search_issue, original.id, "dc:9", clients)
    assert picked == (clients[1],)
    for issue, source, available in (
        (search_issue, "dc:8", clients),
        (search_issue + 1, "dc:9", clients),
        (search_issue, "dc:9", clients[:1]),
    ):
        with pytest.raises(SourceRetryUnavailableError):
            await retry_dc_clients(db_session, issue, original.id, source, available)
    recovery = replace(
        first,
        client_summaries=(replace(failed, status=DcClientSearchStatus.COMPLETED),),
        partial=False,
    )
    retry_id = await record_dc_retry(db_session, bundle.target, recovery)
    await db_session.commit()
    assert retry_id != original.id
    retry = await db_session.get(SearchLog, retry_id)
    await db_session.refresh(original)
    assert original.details["dc_partial"] is True
    assert retry is not None and retry.details["dc_partial"] is False
    assert retry.details["source_warnings"] == []
    with pytest.raises(SourceRetryUnavailableError):
        await retry_dc_clients(db_session, search_issue, retry_id, "dc:9", clients)
