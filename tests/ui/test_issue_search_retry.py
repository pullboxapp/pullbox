"""Manual Issue Search keeps successful providers isolated from a scoped retry."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

from sqlalchemy import select

from pullbox.models.search_log import SearchLog
from pullbox.providers.base import ProviderRegistry
from pullbox.services.airdcpp_search_types import (
    DcClientSearchStatus,
    DcClientSearchSummary,
    DcSearchOutcome,
)
from pullbox.ui import series_detail_routes
from tests.ui import test_search_results_ui as search

if TYPE_CHECKING:
    import pytest
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_db_factory = search._db_factory
session_headers = search.session_headers
client = search.client


def _history_id(html: str) -> int:
    row = re.search(r'data-search-log-id="(\d+)"', html)
    assert row
    return int(row[1])


async def test_failed_indexer_retry_preserves_successful_results_and_history(
    client: AsyncClient,
    _db_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issue = await search._create_issue(_db_factory)
    path = f"/htmx/issues/{issue}/search-results"
    first = search._make_release("Batman 001 (2016).cbz", "Orbit")
    second = search._make_release("Batman 001 (2016).cbr", "Atlas")
    healthy = AsyncMock(return_value=[first])
    failed = AsyncMock(side_effect=TimeoutError("private-provider-error"))
    registry = ProviderRegistry()
    registry.register_indexer(8, SimpleNamespace(name="Orbit", search=healthy))
    registry.register_indexer(9, SimpleNamespace(name="Atlas", search=failed))
    monkeypatch.setattr(
        "pullbox.composition.providers.build_registry", AsyncMock(return_value=(registry, {}))
    )

    initial = await client.get(path)
    assert initial.status_code == 200
    original_id = _history_id(initial.text)
    assert first.title in initial.text and "Orbit" in initial.text
    assert healthy.await_count and failed.await_count
    assert "private-provider-error" not in initial.text
    assert "Atlas" in initial.text and 'data-retry-source="indexer:9"' in initial.text
    assert f'data-retry-log-id="{original_id}"' in initial.text
    healthy.reset_mock()
    failed.reset_mock()
    failed.side_effect = None
    failed.return_value = [second]
    params = {"retry_source": "indexer:9", "retry_log_id": original_id}
    retry = await client.get(path, params=params)
    assert retry.status_code == 200
    assert failed.await_count > 0
    healthy.assert_not_awaited()
    assert first.title not in retry.text
    assert second.title in retry.text and 'data-group="matches"' in retry.text
    assert "data-retry-source" not in retry.text
    retry_id = _history_id(retry.text)
    assert retry_id != original_id

    failed.reset_mock()
    for invalid in (dict(params, retry_source="indexer:8"), dict(params, retry_log_id=retry_id)):
        assert (await client.get(path, params=invalid)).status_code == 409
    healthy.assert_not_awaited()
    failed.assert_not_awaited()
    async with _db_factory() as session:
        logs = (await session.scalars(select(SearchLog).order_by(SearchLog.id))).all()
        assert [log.id for log in logs] == [original_id, retry_id]
        assert [log.results_found for log in logs] == [1, 1]
        assert logs[0].details["source_warnings"] == [
            {"kind": "indexer", "source": "Atlas", "code": "failed"}
        ]
        assert logs[1].details["source_warnings"] == []


async def test_failed_dc_retry_keeps_other_clients_out_of_the_new_stream(
    client: AsyncClient,
    _db_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issue = await search._create_issue(_db_factory)
    root = f"/htmx/issues/{issue}"
    clients = (
        SimpleNamespace(config_id=8, client_name="East"),
        SimpleNamespace(config_id=9, client_name="West"),
    )
    good = DcClientSearchSummary(
        8, "airdcpp:8", "East", DcClientSearchStatus.COMPLETED, 0, 0, 0, 10
    )
    failed = DcClientSearchSummary(9, "airdcpp:9", "West", DcClientSearchStatus.FAILED, 0, 0, 0, 11)
    initial = DcSearchOutcome((), (), (good, failed), 0, 0, 0, 11, True)
    recovery = DcSearchOutcome(
        (search._dc_candidate(9),),
        (),
        (replace(failed, status=DcClientSearchStatus.COMPLETED, raw_count=1, retained_count=1),),
        1,
        1,
        0,
        10,
        False,
    )
    coordinator = SimpleNamespace(search=AsyncMock(side_effect=[initial, recovery]))
    monkeypatch.setattr(series_detail_routes, "get_airdcpp_supervisor_registry", object)
    monkeypatch.setattr(series_detail_routes, "get_airdcpp_search_coordinator", lambda: coordinator)
    monkeypatch.setattr(
        series_detail_routes, "load_airdcpp_search_clients", AsyncMock(return_value=clients)
    )
    monkeypatch.setattr(
        series_detail_routes, "get_settings", lambda: SimpleNamespace(airdcpp_enabled=True)
    )
    monkeypatch.setattr("pullbox.api.v1.issues.build_search_runtime", AsyncMock(return_value=None))

    page = await client.get(root + "/search-results")
    log_id = _history_id(page.text)
    path = root + "/dc-search-results"
    params = {"search_log_id": log_id}
    stream = await client.get(path, params=params)
    assert stream.status_code == 200
    html = json.loads(stream.text.split("data: ")[-1])["html"]
    assert "West" in html and 'data-retry-source="dc:9"' in html
    assert f'data-retry-log-id="{log_id}"' in html
    retry = await client.get(path, params=dict(params, retry_source="dc:9"))
    assert retry.status_code == 200
    html = json.loads(retry.text.split("data: ")[-1])["html"]
    assert "Batman 001 (2016).cbz" in html and "data-retry-source" not in html
    assert (await client.get(path, params=dict(params, retry_source="dc:8"))).status_code == 409
    assert [request.args[0] for request in coordinator.search.await_args_list] == [
        clients,
        (clients[1],),
    ]
    async with _db_factory() as session:
        logs = (await session.scalars(select(SearchLog).order_by(SearchLog.id))).all()
        assert len(logs) == 2
        assert logs[0].id == log_id and logs[0].details["dc_partial"] is True
        assert logs[1].id != log_id and logs[1].details["dc_partial"] is False
        assert logs[1].results_found == 1
