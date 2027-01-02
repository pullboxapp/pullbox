"""Tests for the HTMX interactive search results UI route.

Verifies:
- GET /htmx/issues/{id}/search-results returns 200 with HTML partial
- Confidence badge CSS classes are rendered correctly
- Matched results have grab buttons; rejected results have explicit override grab buttons
- Nonexistent issue returns 404
- No indexers configured returns empty results partial
- Low-confidence results render with correct styling
- Search time is displayed

Run:
    pytest tests/ui/test_search_results_ui.py -v
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from pullbox.core.acquisition import AcquisitionProtocol
from pullbox.models.airdcpp import AirDcppClientSettings
from pullbox.models.client import DownloadClientConfig
from pullbox.models.direct_acquisition import (
    DirectProviderConfig,
    DirectProviderState,
    DirectProviderTrustLevel,
)
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import FileFormat, LibraryFile, LibraryRoot
from pullbox.models.series import Series, SeriesStatus, SeriesType
from pullbox.models.user import User
from pullbox.providers.airdcpp.supervisor import AirDcppSupervisorState
from pullbox.providers.base import ReleaseResult
from pullbox.providers.direct.contract import DirectCandidate, DirectParsedCandidate
from pullbox.services.airdcpp_route_tokens import get_airdcpp_route_token_store
from pullbox.services.airdcpp_search_types import (
    DcMetrics,
    DcRoute,
    DcSearchOutcome,
    DcValidatedCandidate,
)
from pullbox.services.direct_search_coordinator import (
    DirectSearchOutcome,
    DirectSearchProvider,
    DirectValidatedCandidate,
)
from pullbox.services.release_validator import ReleaseValidator
from tests.fixtures.browser_session import browser_headers
from tests.sqlite_schema import create_test_schema

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from typing import Any

os.environ.setdefault("PULLBOX_SECRET_KEY", "test-secret-key-for-search-results-ui")


def _row_action(html: str) -> dict[str, Any]:
    (action,) = re.findall(r"data-release-action='([^']+)'", html)
    return json.loads(action)


@pytest.mark.asyncio
async def test_manual_direct_connect_cooldown_ui_contract(
    client: AsyncClient, _db_factory: async_sessionmaker[AsyncSession]
) -> None:
    issue_id = await _create_issue(_db_factory)
    page = await client.get(f"/issues/{issue_id}/search")
    script = Path("src/pullbox/ui/static/js/issue-search.js").read_text(encoding="utf-8")

    assert page.status_code == 200
    assert re.search(r'data-testid="issue-search-dc-status"[^>]*aria-live="polite"', page.text)
    assert (
        "Direct Connect search will resume in "
        "{seconds} seconds to respect the 45-second hub cooldown."
    ) in script
    assert '"dc-search-status"' in script and '"dc-search-results"' in script
    assert "AbortController" in script


@pytest.mark.asyncio
async def test_manual_direct_connect_result_uses_opaque_queue_route(
    client: AsyncClient, _db_factory: async_sessionmaker[AsyncSession]
) -> None:
    candidate = _dc_candidate(7)
    html = await _dc_stream_rows(client, _db_factory, matched=(candidate,))
    (token,) = re.findall(r'data-dc-route-token="([^"]+)"', html)
    assert _row_action(html)["result"] == {"dc_route_token": token}
    assert candidate.release.download_url not in html
    assert candidate.route.tth not in html
    assert "AirDC++ queueing is enabled in the next acquisition stage" not in html
    script = Path("src/pullbox/ui/static/js/issue-search-actions.js").read_text(encoding="utf-8")
    assert "dc_route_token" in script and '"dc-grab"' in script


@pytest.mark.asyncio
async def test_manual_direct_connect_status_and_stream_are_independent_of_indexers(
    client: AsyncClient,
    _db_factory: async_sessionmaker[AsyncSession],
) -> None:
    issue_id = await _create_issue(_db_factory)
    coordinator = AsyncMock()
    coordinator.cooldown_status.return_value = {7: 12}
    coordinator.search.return_value = DcSearchOutcome(
        matched=(),
        rejected=(),
        client_summaries=(),
        raw_count=0,
        deduplicated_count=0,
        dropped_count=0,
        elapsed_ms=5,
        partial=False,
    )
    operation = SimpleNamespace(config_id=7)

    with (
        patch(
            "pullbox.ui.series_detail_routes.get_airdcpp_supervisor_registry",
            return_value=object(),
        ),
        patch(
            "pullbox.ui.series_detail_routes.get_airdcpp_search_coordinator",
            return_value=coordinator,
        ),
        patch(
            "pullbox.ui.series_detail_routes.load_airdcpp_search_clients",
            new_callable=AsyncMock,
            return_value=(operation,),
        ),
        patch(
            "pullbox.ui.series_detail_routes.get_settings",
            return_value=SimpleNamespace(airdcpp_enabled=True),
        ),
    ):
        status = await client.get(f"/htmx/issues/{issue_id}/dc-search-status")
        stream = await client.get(
            f"/htmx/issues/{issue_id}/dc-search-results",
            headers={"Accept": "text/event-stream", "Cookie": client.headers["Cookie"]},
        )

    assert status.status_code == 200
    assert status.json() == {
        "available": True,
        "client_count": 1,
        "remaining_seconds": 12,
    }
    assert stream.status_code == 200
    assert stream.headers["content-type"].startswith("text/event-stream")
    frames = [frame for frame in stream.text.split("\n\n") if frame.startswith("data: ")]
    final = json.loads(frames[-1][6:])
    assert final["kind"] == "results"
    assert "0 Direct Connect results" in final["summary"]
    coordinator.search.assert_awaited_once()


# ── Test Data ──────────────────────────────────────────────────────────


def _make_release(
    title: str,
    indexer_name: str = "NZBgeek",
    *,
    size_bytes: int | None = 100_000_000,
    age_days: int | None = 5,
    is_torrent: bool = False,
    indexer_id: int | None = None,
) -> ReleaseResult:
    return ReleaseResult(
        title=title,
        indexer_name=indexer_name,
        download_url=f"https://indexer.example.com/dl/{title.replace(' ', '_')}",
        size_bytes=size_bytes,
        age_days=age_days,
        seeders=10 if is_torrent else None,
        leechers=2 if is_torrent else None,
        grabs=50 if not is_torrent else None,
        is_torrent=is_torrent,
        category="comics",
        published_at=None,
        indexer_id=indexer_id,
    )


# ── Fixtures ───────────────────────────────────────────────────────────


@pytest.fixture
async def _db_factory() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await create_test_schema(conn)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.fixture
async def session_headers(
    _db_factory: async_sessionmaker[AsyncSession],
    seeded_user_password_hash: str,
) -> dict[str, str]:
    return await browser_headers(_db_factory, "uisearchuser", seeded_user_password_hash)


@pytest.fixture
async def client(
    _db_factory: async_sessionmaker[AsyncSession],
    session_headers: dict[str, str],
) -> AsyncGenerator[AsyncClient, None]:
    """HTTP client with an authenticated browser session."""
    from pullbox.api.deps import get_db_dep
    from pullbox.api.middleware import reset_setup_cache
    from pullbox.app import create_app

    app = create_app()
    # Keep setup/auth middleware on the same in-memory database as the route deps.
    app.state.db_session_factory = _db_factory

    async def _override_db() -> AsyncGenerator[AsyncSession, None]:
        async with _db_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db_dep] = _override_db
    reset_setup_cache()

    transport = ASGITransport(app=app)  # type: ignore[arg-type]
    async with AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers=session_headers,
    ) as ac:
        yield ac

    app.dependency_overrides.clear()
    reset_setup_cache()


async def _create_issue(
    factory: async_sessionmaker[AsyncSession],
    *,
    series_title: str = "Batman",
    year_start: int = 2016,
    issue_number: float = 1.0,
) -> int:
    """Seed a series + issue, return the issue_id."""
    async with factory() as session:
        series = Series(
            comicvine_id=99900,
            title=series_title,
            sort_title=series_title,
            year_start=year_start,
            status=SeriesStatus.CONTINUING,
            series_type=SeriesType.STANDARD,
            monitored=True,
            issue_count=1,
        )
        session.add(series)
        await session.flush()

        issue = Issue(
            series_id=series.id,
            comicvine_id=50001,
            issue_number=issue_number,
            title=f"Issue #{int(issue_number)}",
            status=IssueStatus.WANTED,
        )
        session.add(issue)
        await session.commit()
        return issue.id


def _dc_candidate(config_id: int, title: str = "Batman 001 (2016).cbz") -> DcValidatedCandidate:
    tth = "CUO74LMZUQMQCBR5UKTIFJPO32LVUH5VZBOL54Y"
    release = ReleaseResult(
        title=title,
        indexer_name="Dedicated Air",
        download_url=f"airdcpp://client/{config_id}/tth/{tth}",
        size_bytes=100_000_000,
        age_days=None,
        seeders=None,
        leechers=None,
        grabs=None,
        is_torrent=False,
        category=None,
        published_at=None,
        protocol=AcquisitionProtocol.DC,
    )
    matched, rejected = ReleaseValidator().validate_all_results(
        [release],
        wanted_series="Batman",
        wanted_issue=1,
        wanted_year=2016,
    )
    validation = (matched + rejected)[0]
    return DcValidatedCandidate(
        release=release,
        validation=validation,
        route=DcRoute(
            client_config_id=config_id,
            client_identity=f"airdcpp:{config_id}",
            search_instance_id=44,
            grouped_result_id="opaque-result",
            result_expires_at=datetime.now(UTC) + timedelta(minutes=5),
            tth=tth,
            size_bytes=100_000_000,
        ),
        metrics=DcMetrics(2, 1, 2, 1_000_000),
    )


@pytest.mark.asyncio
async def test_dc_metadata_conflict_displays_the_review_reason(
    client: AsyncClient, _db_factory: async_sessionmaker[AsyncSession]
) -> None:
    from pullbox.models.library import MatchConfidence

    result = _dc_candidate(7)
    reason = "Binding differs: expected hardcover, found trade paperback."
    review = replace(result.validation, confidence=MatchConfidence.LOW, review_reason=reason)
    candidate = replace(result, validation=review)
    html = await _dc_stream_rows(client, _db_factory, matched=(candidate,))
    assert f"<small>{reason}</small>" in html
    assert f"<p>{reason}</p>" in html and "data-inspector-content" in html
    assert reason in _row_action(html)["review"]["message"]
    assert 'pill-warning">Low' in html


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", [False, True])
async def test_manual_direct_connect_grab_persists_exact_client_queue_intent(
    client: AsyncClient,
    _db_factory: async_sessionmaker[AsyncSession],
    owned: bool,
) -> None:
    issue_id = await _create_issue(_db_factory)
    async with _db_factory() as session:
        config = DownloadClientConfig(
            name="Dedicated Air",
            client_type=DownloadClientType.AIRDCPP,
            url="http://air.example.test:5600",
            enabled=True,
            priority=20,
        )
        session.add(config)
        await session.flush()
        session.add(AirDcppClientSettings(client_config_id=config.id))
        user_id = (await session.execute(select(User.id))).scalar_one()
        if owned:
            root = LibraryRoot(name="Library", path="/comics")
            session.add(root)
            await session.flush()
            session.add(
                LibraryFile(
                    issue_id=issue_id,
                    library_root_id=root.id,
                    file_path="/comics/existing.cbz",
                    file_name="existing.cbz",
                    file_size=100,
                    file_format=FileFormat.CBZ,
                    file_modified_at=datetime.now(UTC),
                )
            )
        await session.commit()
        config_id = config.id

    token = get_airdcpp_route_token_store().issue(
        _dc_candidate(config_id),
        issue_id=issue_id,
        user_id=user_id,
        search_log_id=None,
    )
    api = AsyncMock()
    api.download_search_result.return_value = SimpleNamespace(id=91, merged=False)
    supervisor = SimpleNamespace(
        state=AirDcppSupervisorState.READY,
        api_client=api,
    )
    registry = SimpleNamespace(get=lambda selected: supervisor if selected == config_id else None)

    with (
        patch(
            "pullbox.api.v1.issues.get_airdcpp_supervisor_registry",
            return_value=registry,
        ),
        patch(
            "pullbox.api.v1.issues.get_settings",
            return_value=SimpleNamespace(airdcpp_enabled=True),
        ),
    ):
        if owned:
            unconfirmed = await client.post(
                f"/api/v1/issues/{issue_id}/dc-grab",
                json={"dc_route_token": token},
            )
            assert unconfirmed.status_code == 409
            assert "Download replacement" in unconfirmed.text
            api.download_search_result.assert_not_awaited()
        response = await client.post(
            f"/api/v1/issues/{issue_id}/dc-grab",
            json={"dc_route_token": token, "replace_existing_file": owned},
        )

    assert response.status_code == 201
    assert response.json()["bundle_id"] == 91
    api.download_search_result.assert_awaited_once()
    async with _db_factory() as session:
        history = (await session.execute(select(DownloadHistory))).scalar_one()
        assert history.download_client_config_id == config_id
        assert history.state is DownloadState.SENT
        assert history.replace_existing_file is owned


# ── Tests ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "title,override,status",
    [
        ("Superman 001 (2016).cbz", False, 409),
        ("Superman 001 (2016).cbz", True, 201),
        ("Batman 001-005 (2016).cbz", True, 409),
        ("Batman 001 (B Story) (2016).cbz", True, 409),
        ("Batman 001 preview (2016).cbz", True, 409),
        ("Batman 001 audiobook (2016).cbz", True, 409),
    ],
)
async def test_dc_rejected_grab_requires_explicit_eligible_override(
    client, _db_factory, title, override, status
):
    issue_id = await _create_issue(_db_factory)
    async with _db_factory() as session:
        config = DownloadClientConfig(
            name="Dedicated Air",
            client_type=DownloadClientType.AIRDCPP,
            url="http://air.example.test:5600",
            enabled=True,
            priority=20,
        )
        session.add(config)
        await session.flush()
        session.add(AirDcppClientSettings(client_config_id=config.id))
        user_id = (await session.execute(select(User.id))).scalar_one()
        await session.commit()
        config_id = config.id
    candidate = _dc_candidate(config_id, title)
    assert not candidate.validation.is_match
    store = get_airdcpp_route_token_store()
    token = store.issue(candidate, issue_id=issue_id, user_id=user_id, search_log_id=None)
    api = AsyncMock()
    api.download_search_result.return_value = SimpleNamespace(id=91, merged=False)
    registry = SimpleNamespace(
        get=lambda _: SimpleNamespace(
            state=AirDcppSupervisorState.READY,
            api_client=api,
        )
    )
    with (
        patch("pullbox.api.v1.issues.get_airdcpp_supervisor_registry", return_value=registry),
        patch(
            "pullbox.api.v1.issues.get_settings", return_value=SimpleNamespace(airdcpp_enabled=True)
        ),
    ):
        response = await client.post(
            f"/api/v1/issues/{issue_id}/dc-grab",
            json={
                "dc_route_token": token,
                "override_rejection": override,
            },
        )
        assert response.status_code == status, response.text
        if status == 201:
            replay = await client.post(
                f"/api/v1/issues/{issue_id}/dc-grab",
                json={
                    "dc_route_token": token,
                    "override_rejection": True,
                },
            )
            assert replay.status_code == 201
            assert replay.json()["download_id"] == response.json()["download_id"]
            second_token = store.issue(
                candidate, issue_id=issue_id, user_id=user_id, search_log_id=None
            )
            duplicate = await client.post(
                f"/api/v1/issues/{issue_id}/dc-grab",
                json={
                    "dc_route_token": second_token,
                    "override_rejection": True,
                },
            )
            assert duplicate.status_code == 409
            api.download_search_result.assert_awaited_once()
        else:
            api.download_search_result.assert_not_awaited()
            async with _db_factory() as session:
                assert (await session.scalars(select(DownloadHistory))).all() == []


async def _dc_stream_rows(
    client: AsyncClient,
    _db_factory: async_sessionmaker[AsyncSession],
    *,
    matched: tuple[DcValidatedCandidate, ...] = (),
    rejected: tuple[DcValidatedCandidate, ...] = (),
) -> str:
    issue_id = await _create_issue(_db_factory)
    coordinator = AsyncMock()
    coordinator.search.return_value = DcSearchOutcome(
        matched=matched,
        rejected=rejected,
        client_summaries=(),
        raw_count=len(matched) + len(rejected),
        deduplicated_count=len(matched) + len(rejected),
        dropped_count=0,
        elapsed_ms=5,
        partial=False,
    )
    with (
        patch(
            "pullbox.ui.series_detail_routes.get_airdcpp_supervisor_registry", return_value=object()
        ),
        patch(
            "pullbox.ui.series_detail_routes.get_airdcpp_search_coordinator",
            return_value=coordinator,
        ),
        patch(
            "pullbox.ui.series_detail_routes.load_airdcpp_search_clients",
            new_callable=AsyncMock,
            return_value=(SimpleNamespace(config_id=7),),
        ),
        patch(
            "pullbox.ui.series_detail_routes.get_settings",
            return_value=SimpleNamespace(airdcpp_enabled=True),
        ),
    ):
        stream = await client.get(f"/htmx/issues/{issue_id}/dc-search-results")
    assert stream.status_code == 200
    final = json.loads([f for f in stream.text.split("\n\n") if f.startswith("data: ")][-1][6:])
    return final["html"]


@pytest.mark.asyncio
async def test_dc_stream_offers_override_only_for_semantic_rejections(
    client: AsyncClient, _db_factory: async_sessionmaker[AsyncSession]
) -> None:
    semantic = _dc_candidate(7, "Superman 001 (2016).cbz")
    pack = _dc_candidate(7, "Batman 001-005 (2016).cbz")
    html = await _dc_stream_rows(client, _db_factory, rejected=(semantic, pack))
    rows = re.findall(r'<tr[^>]*data-group="rejected"[^>]*>(.*?)</tr>', html, re.S)
    eligible, blocked = rows
    assert semantic.release.title in eligible and pack.release.title in blocked
    action = _row_action(eligible)
    (token,) = re.findall(r'data-dc-route-token="([^"]+)"', eligible)
    assert 'data-dc-override="true"' in eligible
    assert action["result"] == {"dc_route_token": token, "override_rejection": True}
    assert action["review"]["confirmText"] == "Grab anyway"
    assert semantic.validation.rejection_reason in action["review"]["message"]
    assert "data-grab-blocked>Cannot override" in blocked
    assert "data-dc-route-token" not in blocked and "data-release-action" not in blocked


@pytest.mark.asyncio
@pytest.mark.parametrize("dc_only", [False, True])
async def test_manual_dc_stream_extends_only_its_own_history_once(client, _db_factory, dc_only):
    from pullbox.models.search_log import SearchLog, SearchType

    issue_id = await _create_issue(_db_factory)
    async with _db_factory() as s:
        record = SearchLog(
            issue_id=issue_id,
            series_title="Batman",
            issue_number=1,
            search_type=SearchType.MANUAL,
            results_found=1,
            results_rejected=1,
            details={
                "results_count": 1,
                "validated_count": 0,
                "source_counts": {"indexer": {"found": 1, "matched": 0, "rejected": 1}},
            },
        )
        s.add(record)
        await s.commit()
        log_id = record.id
    coordinator = AsyncMock()
    coordinator.search.return_value = DcSearchOutcome(
        (_dc_candidate(7, "Batman 001 (2016).cbz"),),
        (_dc_candidate(7, "Superman 001 (2016).cbz"),),
        (),
        2,
        2,
        0,
        5,
        False,
    )
    with (
        patch(
            "pullbox.ui.series_detail_routes.get_airdcpp_supervisor_registry", return_value=object()
        ),
        patch(
            "pullbox.ui.series_detail_routes.get_airdcpp_search_coordinator",
            return_value=coordinator,
        ),
        patch(
            "pullbox.ui.series_detail_routes.load_airdcpp_search_clients",
            new_callable=AsyncMock,
            return_value=(SimpleNamespace(config_id=7),),
        ),
        patch(
            "pullbox.ui.series_detail_routes.get_settings",
            return_value=SimpleNamespace(airdcpp_enabled=True),
        ),
    ):
        original_id = log_id
        if dc_only:
            with patch("pullbox.api.v1.issues.build_search_runtime", return_value=None):
                page = await client.get(f"/htmx/issues/{issue_id}/search-results")
            row = re.search(r'data-search-log-id="(\d+)"', page.text)
            assert row
            log_id = int(row[1])
            assert log_id != original_id
        for _ in range(2):
            resp = await client.get(
                f"/htmx/issues/{issue_id}/dc-search-results?search_log_id={log_id}"
            )
            assert resp.status_code == 200
    async with _db_factory() as s:
        saved = await s.get(SearchLog, log_id)
        assert saved.results_found == saved.details["results_count"] == (2 if dc_only else 3)
        assert saved.results_rejected == (1 if dc_only else 2)
        if dc_only:
            assert (await s.get_one(SearchLog, original_id)).results_found == 1
        assert saved.details["best_match"]["source_kind"] == "dc"
        assert saved.details["validated_count"] == 1
        assert "airdcpp://" not in str(saved.details)
        assert "dc_route_token" not in str(saved.details)


@pytest.mark.asyncio
async def test_dedicated_search_page_keeps_context_without_searching_on_render(
    client: AsyncClient, _db_factory: async_sessionmaker[AsyncSession]
) -> None:
    issue_id = await _create_issue(_db_factory)
    path = f"/issues/{issue_id}/search"
    with patch("pullbox.api.v1.issues._run_issue_search") as search:
        page = await client.get(path, params={"origin": "series", "return_query": "page=3&q=A+B"})
        search.assert_not_called()
    assert page.status_code == 200
    assert 'data-testid="issue-search-page"' in page.text
    assert f"/series/1?page=3&amp;q=A+B#issue-search-origin-{issue_id}" in page.text
    assert "Batman" in page.text
    assert "issue-search.js" in page.text
    assert 'data-testid="issue-search-modal"' not in page.text
    assert page.text.count('data-local-sort="size"') == 2
    assert page.text.count('role="tabpanel"') == 2
    assert (await client.get("/issues/99999/search")).status_code == 404
    assert (await client.get(path, params={"release_selection": "{}"})).status_code == 409
    fallback = await client.get(path, params={"origin": "https://other.invalid"})
    assert f"/issues/{issue_id}#issue-search-origin-{issue_id}" in fallback.text
    old = await client.get(f"/issues/{issue_id}?replacement=search")
    assert old.status_code == 303
    assert old.headers["location"] == path


@pytest.mark.asyncio
async def test_htmx_search_results_returns_partial(
    client: AsyncClient,
    _db_factory: async_sessionmaker[AsyncSession],
) -> None:
    """GET /htmx/issues/{id}/search-results returns 200 with HTML content."""
    issue_id = await _create_issue(_db_factory)

    mock_results = [
        _make_release("Batman 001 (2016).cbz"),
        _make_release("Superman 005 (2020).cbr"),
    ]

    mock_registry = AsyncMock()
    with (
        patch(
            "pullbox.composition.providers.build_registry",
            new_callable=AsyncMock,
            return_value=(mock_registry, {}),
        ),
        patch(
            "pullbox.services.search_service.SearchService.search_for_issue",
            new_callable=AsyncMock,
            return_value=mock_results,
        ),
    ):
        resp = await client.get(f"/htmx/issues/{issue_id}/search-results")

    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    html = resp.text
    assert 'data-testid="issue-search-results"' in html
    assert 'data-testid="issue-search-results-summary"' in html
    assert "data-search-batch" in html
    assert "data-row-key=" in html and "data-sort-values=" in html
    assert 'data-group="matches"' in html and 'data-group="rejected"' in html
    assert "sortBy(" not in html
    # Should contain at least one result title
    assert "Batman 001 (2016).cbz" in html


@pytest.mark.asyncio
async def test_confidence_badges_rendered(
    client: AsyncClient,
    _db_factory: async_sessionmaker[AsyncSession],
) -> None:
    """HTML response contains confidence badge CSS classes for matched results."""
    issue_id = await _create_issue(_db_factory)
    async with _db_factory() as session:
        issue = await session.get_one(Issue, issue_id)
        issue.store_date = date(2016, 6, 15)
        await session.commit()

    mock_results = [
        _make_release("Batman 001 (2016).cbz"),  # HIGH (exact + year)
        _make_release("Batman 001.cbz"),  # MEDIUM (exact, no year)
    ]

    mock_registry = AsyncMock()
    with (
        patch(
            "pullbox.composition.providers.build_registry",
            new_callable=AsyncMock,
            return_value=(mock_registry, {}),
        ),
        patch(
            "pullbox.services.search_service.SearchService.search_for_issue",
            new_callable=AsyncMock,
            return_value=mock_results,
        ),
    ):
        resp = await client.get(f"/htmx/issues/{issue_id}/search-results")

    assert resp.status_code == 200
    html = resp.text
    assert 'pill-success">High' in html
    assert 'pill-warning">Medium' in html


@pytest.mark.asyncio
async def test_grab_button_present_for_matched(
    client: AsyncClient,
    _db_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Each Grab targets its own source, and a rejected release needs an explicit override."""
    issue_id = await _create_issue(_db_factory)

    match = _make_release("Batman 001 (2016).cbz", indexer_id=42)
    mirror = replace(
        match,
        indexer_name="Mirror",
        indexer_id=23,
        download_url="https://mirror.example.com/dl/batman",
    )
    rejected = _make_release("Superman 005 (2020).cbr", indexer_id=17)
    mock_results = [rejected, match, mirror]

    mock_registry = AsyncMock()
    with (
        patch(
            "pullbox.composition.providers.build_registry",
            new_callable=AsyncMock,
            return_value=(mock_registry, {}),
        ),
        patch(
            "pullbox.services.search_service.SearchService.search_for_issue",
            new_callable=AsyncMock,
            return_value=mock_results,
        ),
    ):
        resp = await client.get(f"/htmx/issues/{issue_id}/search-results")

    assert resp.status_code == 200
    html = resp.text
    # Equal titles from two providers must keep their own action and inspector.
    rows = re.findall(
        r'<tr\b[^>]*data-testid="issue-search-results-(matched|rejected)-row"[^>]*>(.*?)</tr>',
        html,
        re.S,
    )
    assert [kind for kind, _ in rows] == ["matched", "matched", "rejected"]
    for (kind, row), release in zip(rows, [match, mirror, rejected], strict=True):
        (button,) = re.findall(r"<button\b[^>]*data-release-action=[^>]*>", row)
        action = _row_action(button)
        assert f"<td>{release.indexer_name}</td>" in row
        assert action["issueId"] == issue_id
        assert action["result"]["indexer_id"] == release.indexer_id
        assert action["result"]["download_url"] == release.download_url
        assert ('data-rejection-reason="' in button) == (kind == "rejected")
        assert f'data-indexer-id="{release.indexer_id}"' in button
        assert f'data-indexer="{release.indexer_name}"' in button
        assert f'data-title="{release.title}"' in button
        assert f'data-url="{release.download_url}"' in button
        (inspector,) = re.findall(r"<template data-inspector-content>(.*?)</template>", row, re.S)
        if kind == "matched":
            assert "data-grab-label>Grab</span>" in row and action["review"] is None
            assert f'data-block-title="{release.title}"' in inspector
        else:
            assert "Rejected" in row and "data-block-title" not in row
            assert "data-grab-label>Review</span>" in row and 'aria-haspopup="dialog"' in button
            assert action["review"]["confirmText"] == "Grab anyway"
            assert action["rejection"] and action["rejection"] in action["review"]["message"]


@pytest.mark.asyncio
async def test_direct_result_uses_unified_table_and_server_issued_grab_identity(
    client: AsyncClient,
    _db_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Direct results share the table without exposing provider download URLs."""
    issue_id = await _create_issue(_db_factory)
    async with _db_factory() as session:
        config = DirectProviderConfig(
            provider_id="pullbox.getcomics",
            display_name="GetComics",
            endpoint="http://getcomics-provider:8780",
            enabled=True,
            priority=10,
            state=DirectProviderState.HEALTHY,
            trust_level=DirectProviderTrustLevel.VERIFIED_PULLBOX,
        )
        session.add(config)
        await session.flush()
        provider_id = config.id
        await session.commit()

    provider = DirectSearchProvider(
        provider_config_id=provider_id,
        provider_identity="pullbox.getcomics",
        display_name="GetComics",
        endpoint="http://getcomics-provider:8780",
        bearer_token="provider-token-with-enough-length",
        allow_private_http=True,
        source_domains=("getcomics.org",),
    )
    candidate = DirectCandidate(
        provider_candidate_id="getcomics:batman-1",
        source_reference="https://getcomics.org/batman-1",
        display_title="Batman 001 (2016)",
        raw_title="Batman 001 (2016) (Digital).cbz",
        parsed=DirectParsedCandidate(
            series_title="Batman",
            issue_numbers=["1"],
            year=2016,
            format="cbz",
            quality="digital",
        ),
        provider_confidence=0.98,
    )
    release = _make_release(candidate.raw_title, indexer_name="GetComics")
    validation = ReleaseValidator().validate_all_results(
        [release],
        wanted_series="Batman",
        wanted_issue=1,
        wanted_year=2016,
    )[0][0]
    direct_outcome = DirectSearchOutcome(
        matched=(DirectValidatedCandidate(provider, candidate, release, validation),),
        rejected=(),
        failures=(),
        providers_searched=1,
        elapsed_ms=5,
    )

    with (
        patch(
            "pullbox.composition.providers.build_registry",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "pullbox.services.direct_search_coordinator.load_direct_search_providers",
            new_callable=AsyncMock,
            return_value=(provider,),
        ),
        patch(
            "pullbox.services.search_service.SearchService._search_direct_safely",
            new_callable=AsyncMock,
            return_value=direct_outcome,
        ),
    ):
        response = await client.get(f"/htmx/issues/{issue_id}/search-results")

    assert response.status_code == 200
    html = response.text
    assert "<td>GetComics</td>" in html and "<td>Direct</td>" in html
    assert "<dt>Source</dt><dd>GetComics · Direct</dd>" in html
    assert "Issue 1" in html
    assert "CBZ" in html
    assert "Digital" in html
    (attempt,) = re.findall(r'data-direct-attempt="(\d+)"', html)
    assert _row_action(html)["result"] == {"direct_attempt_id": int(attempt)}
    log_id = int(re.search(r'data-search-log-id="(\d+)"', html)[1])
    from pullbox.models.search_log import SearchLog

    async with _db_factory() as session:
        record = await session.get_one(SearchLog, log_id)
        assert record.details["best_match"]["source_kind"] == "direct"
        assert record.details["best_match"]["indexer"] == "GetComics"
        assert record.details["best_match"]["confidence"] == record.best_confidence
    assert "direct://candidate/" not in html and release.download_url not in html

    script = Path("src/pullbox/ui/static/js/issue-search-actions.js").read_text(encoding="utf-8")
    assert '"direct-grab"' in script
    assert "direct_attempt_id" in script


@pytest.mark.asyncio
async def test_empty_results_message(
    client: AsyncClient,
    _db_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Empty search results show a 'no results' message."""
    issue_id = await _create_issue(_db_factory)

    mock_registry = AsyncMock()
    with (
        patch(
            "pullbox.composition.providers.build_registry",
            new_callable=AsyncMock,
            return_value=(mock_registry, {}),
        ),
        patch(
            "pullbox.services.search_service.SearchService.search_for_issue",
            new_callable=AsyncMock,
            return_value=[],
        ),
    ):
        resp = await client.get(f"/htmx/issues/{issue_id}/search-results")

    assert resp.status_code == 200
    html = resp.text
    assert "No results found" in html
    assert "configured search sources" in html
    assert "indexer settings" not in html
    assert 'data-testid="issue-search-results-empty-state"' in html


@pytest.mark.asyncio
async def test_nonexistent_issue_returns_404(client: AsyncClient) -> None:
    """Missing issue returns 404."""
    resp = await client.get("/htmx/issues/99999/search-results")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_no_indexers_returns_empty_partial(
    client: AsyncClient,
    _db_factory: async_sessionmaker[AsyncSession],
) -> None:
    """No configured indexers returns the partial with empty results."""
    issue_id = await _create_issue(_db_factory)

    with patch(
        "pullbox.composition.providers.build_registry",
        new_callable=AsyncMock,
        return_value=None,
    ):
        resp = await client.get(f"/htmx/issues/{issue_id}/search-results")

    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    html = resp.text
    assert "No results found" in html


@pytest.mark.asyncio
async def test_low_confidence_badge_rendered(
    client: AsyncClient,
    _db_factory: async_sessionmaker[AsyncSession],
) -> None:
    """LOW confidence fuzzy matches render with orange badge styling."""
    issue_id = await _create_issue(_db_factory)

    mock_results = [
        _make_release("Batmans 001.cbz"),  # fuzzy match, no year → LOW
    ]

    mock_registry = AsyncMock()
    with (
        patch(
            "pullbox.composition.providers.build_registry",
            new_callable=AsyncMock,
            return_value=(mock_registry, {}),
        ),
        patch(
            "pullbox.services.search_service.SearchService.search_for_issue",
            new_callable=AsyncMock,
            return_value=mock_results,
        ),
    ):
        resp = await client.get(f"/htmx/issues/{issue_id}/search-results")

    assert resp.status_code == 200
    html = resp.text
    assert "pill-warning" in html


@pytest.mark.asyncio
async def test_search_time_displayed(
    client: AsyncClient,
    _db_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Search time is rendered with a compact unit in the results header."""
    issue_id = await _create_issue(_db_factory)

    mock_results = [_make_release("Batman 001 (2016).cbz")]

    mock_registry = AsyncMock()
    with (
        patch(
            "pullbox.composition.providers.build_registry",
            new_callable=AsyncMock,
            return_value=(mock_registry, {}),
        ),
        patch(
            "pullbox.services.search_service.SearchService.search_for_issue",
            new_callable=AsyncMock,
            return_value=mock_results,
        ),
    ):
        resp = await client.get(f"/htmx/issues/{issue_id}/search-results")

    assert resp.status_code == 200
    html = resp.text
    assert re.search(r"\b\d+(?:\.\d)?(?:ms|s)\b", html)


@pytest.mark.asyncio
async def test_torrent_peers_render_as_plain_row_text(
    client: AsyncClient,
    _db_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Torrent peers render inline in the row instead of inside a pill."""
    issue_id = await _create_issue(_db_factory)

    mock_results = [
        _make_release("Batman 001 (2016).cbz", is_torrent=True),
    ]

    mock_registry = AsyncMock()
    with (
        patch(
            "pullbox.composition.providers.build_registry",
            new_callable=AsyncMock,
            return_value=(mock_registry, {}),
        ),
        patch(
            "pullbox.services.search_service.SearchService.search_for_issue",
            new_callable=AsyncMock,
            return_value=mock_results,
        ),
    ):
        resp = await client.get(f"/htmx/issues/{issue_id}/search-results")

    assert resp.status_code == 200
    html = resp.text
    assert "10 / 2" in html
    assert re.search(r'class="pill[^"]*">\s*10 / 2\s*</span>', html) is None


@pytest.mark.asyncio
async def test_rejection_reason_displayed(
    client: AsyncClient,
    _db_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Rejected results show the specific rejection reason text."""
    issue_id = await _create_issue(_db_factory)

    mock_results = [
        _make_release("Superman 005 (2020).cbr"),  # series mismatch
        _make_release("Batman 001 (2016) covers only.cbz"),  # ignore word
    ]

    mock_registry = AsyncMock()
    with (
        patch(
            "pullbox.composition.providers.build_registry",
            new_callable=AsyncMock,
            return_value=(mock_registry, {}),
        ),
        patch(
            "pullbox.services.search_service.SearchService.search_for_issue",
            new_callable=AsyncMock,
            return_value=mock_results,
        ),
    ):
        resp = await client.get(f"/htmx/issues/{issue_id}/search-results")

    assert resp.status_code == 200
    html = resp.text
    # Should contain both rejected items
    assert "rejected" in html.lower()
    assert "Superman 005 (2020).cbr" in html


@pytest.mark.asyncio
async def test_result_counts_in_header(
    client: AsyncClient,
    _db_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Header shows matched and rejected counts."""
    issue_id = await _create_issue(_db_factory)

    mock_results = [
        _make_release("Batman 001 (2016).cbz"),  # match
        _make_release("Superman 005 (2020).cbr"),  # reject
        _make_release("Random Garbage"),  # reject
    ]

    mock_registry = AsyncMock()
    with (
        patch(
            "pullbox.composition.providers.build_registry",
            new_callable=AsyncMock,
            return_value=(mock_registry, {}),
        ),
        patch(
            "pullbox.services.search_service.SearchService.search_for_issue",
            new_callable=AsyncMock,
            return_value=mock_results,
        ),
    ):
        resp = await client.get(f"/htmx/issues/{issue_id}/search-results")

    assert resp.status_code == 200
    html = resp.text
    assert 'data-testid="issue-search-results-summary"' in html
    assert re.search(r">\s*1\s*</span>\s*matched", html)
    assert re.search(r">\s*2\s*</span>\s*rejected", html)


def test_result_identity_is_scoped_and_sorting_uses_typed_values() -> None:
    from pullbox.ui.issue_search import dc_release, release_row

    issue = {"id": 11, "series_id": 3, "issue_number": 1}
    item = {
        "title": "Batman 001.cbz",
        "download_url": "https://indexer.invalid/1",
        "indexer_id": 1,
        "indexer_name": "Atlas",
        "size_bytes": 0,
        "confidence": "high",
        "quality_score": 2,
        "method": "Usenet",
        "match_details": {"parsed_issue": 1},
        "auto_grabbable": True,
    }
    row = release_row(item, issue=issue, rejected=False)
    assert row.key == release_row(item, issue=issue, rejected=False, search_log_id=7).key
    assert "indexer.invalid" not in row.key
    mirror = release_row(
        dict(item, indexer_id=2, confidence="low", size_bytes=None, quality_score=99),
        issue=issue,
        rejected=False,
    )
    assert mirror.key != row.key
    assert row.sort_values["size"] == 0 and mirror.sort_values["size"] is None
    assert row.sort_values["confidence"] > mirror.sort_values["confidence"]
    dc = _dc_candidate(7)
    first = dc_release(dc, issue=issue, token="first", rejected=False)
    later = dc_release(dc, issue=issue, token="second", rejected=False)
    assert first.key == later.key and first.action != later.action


def test_bad_provider_info_link_does_not_discard_the_search() -> None:
    from pullbox.ui.issue_search import release_row

    issue = {"id": 11, "series_id": 3, "issue_number": 1}
    item = {"title": "Batman 001.cbz", "method": "Usenet", "indexer_name": "Atlas"}
    for url in ("https://[broken", "https:", "mailto:someone@example.com"):
        row = release_row({**item, "info_url": url}, issue=issue, rejected=False)
        assert not row.item.get("info_url")
