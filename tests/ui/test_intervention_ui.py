"""Tests for the Intervention Queue UI page — ESM Phase 2, Task 2.5.

Covers:
- GET /intervention returns 200 with HTML page
- Empty queue shows "No pending matches" message
- POST /htmx/intervention/{id}/approve returns success partial
- POST /htmx/intervention/{id}/reject returns dismissed partial
- Queue list with pending matches renders cards
- Count badge endpoint returns HTML fragment

Run:
    pytest tests/ui/test_intervention_ui.py -v
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from pullbox.core.events import EventBus
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.models.series import Series, SeriesStatus, SeriesType
from pullbox.models.user import APIKey, User
from pullbox.providers.base import ProviderRegistry
from pullbox.providers.download.sabnzbd import SABnzbdClient
from pullbox.services.download_service import DownloadService
from tests.sqlite_schema import create_test_schema

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

os.environ.setdefault("PULLBOX_SECRET_KEY", "test-secret-key-for-intervention-ui")


@pytest.fixture
async def submission(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[AsyncMock, None]:
    sab = SABnzbdClient("http://localhost:8080", "fixture")
    registry = ProviderRegistry()
    registry.register_download_client(1, sab, priority=10)
    service = DownloadService(registry, EventBus())
    monkeypatch.setattr(
        "pullbox.composition.services.build_domain_download_service",
        AsyncMock(return_value=(service, {})),
    )
    await sab.close()
    send = AsyncMock()

    async def transport(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, content=b"<nzb/>")
        return await send()

    async with AsyncClient(transport=httpx.MockTransport(transport)) as http:
        sab._client = http
        yield send


@pytest.mark.parametrize("ui", [True, False])
@pytest.mark.parametrize("bulk", [True, False])
async def test_refused_approval_keeps_match_and_failed_history(
    client: AsyncClient,
    _db_factory: async_sessionmaker[AsyncSession],
    submission: AsyncMock,
    ui: bool,
    bulk: bool,
) -> None:
    pid, other = await _seed_pending_matches(_db_factory, count=2)
    submission.side_effect = [
        httpx.Response(200, json={"status": False, "error": "private-client-token"}),
        httpx.Response(200, json={"nzo_ids": ["accepted"]}),
    ]
    base = "/htmx/intervention" if ui else "/api/v1/intervention"
    if bulk:
        url = f"{base}/bulk-approve"
        if ui:
            response = await client.post(url, data={"ids": f"{pid},{other}"})
            assert "1 approved" in response.text and "1 failed" in response.text
            assert "refused" in response.text
        else:
            response = await client.post(url, json={"ids": [pid, other]})
            data = response.json()
            assert (data["succeeded"], data["failed"], data["skipped"]) == (1, 1, 0)
            assert "refused" in data["results"][0]["error"]
    else:
        response = await client.post(
            f"{base}/{pid}/approve", headers={"HX-Target": "intervention-queue-results"}
        )
        if ui:
            assert response.headers.get("HX-Reswap") == "none"
            toast = json.loads(response.headers["HX-Trigger"])["toast"]
            assert toast["level"] == "error" and "refused" in toast["message"]
        else:
            assert response.status_code == 502 and "refused" in response.json()["detail"]
    assert "private-client-token" not in response.text + str(response.headers)
    async with _db_factory() as session:
        match = await session.get_one(PendingMatch, pid)
        assert match.status == "pending" and not match.resolved_at and not match.resolved_by
        history = list(await session.scalars(select(DownloadHistory).order_by(DownloadHistory.id)))
        assert history[0].state == DownloadState.FAILED
        assert "private-client-token" not in (history[0].error_message or "")
        if bulk:
            assert history[1].state == DownloadState.SENT
            assert (await session.get_one(PendingMatch, other)).status == "approved"
    if not bulk:
        retry = await client.post(f"/api/v1/intervention/{pid}/approve")
        assert retry.status_code == 201 and retry.json()["status"] == "sent"
    assert submission.await_count == 2


async def test_descriptor_timeout_does_not_hold_an_unsent_review(
    client: AsyncClient,
    _db_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pullbox.models.indexer import IndexerConfig, IndexerType

    [pid] = await _seed_pending_matches(_db_factory, count=1)
    async with _db_factory.begin() as session:
        indexer = IndexerConfig(
            name="fixture",
            indexer_type=IndexerType.TORZNAB,
            url="https://indexer.test",
            api_key="fixture",
        )
        session.add(indexer)
        await session.flush()
        pending = await session.get_one(PendingMatch, pid)
        pending.is_torrent = True
        pending.indexer_id = indexer.id

    registry = ProviderRegistry()
    torrent = AsyncMock(client_type="transmission")
    registry.register_download_client(1, torrent, priority=10)
    source = AsyncMock()
    source.fetch_torrent_descriptor.side_effect = TimeoutError("private-indexer-token")
    registry.register_indexer(indexer.id, source)
    monkeypatch.setattr(
        "pullbox.composition.services.build_domain_download_service",
        AsyncMock(return_value=(DownloadService(registry, EventBus()), {})),
    )
    for _ in range(2):
        response = await client.post(f"/api/v1/intervention/{pid}/approve")
        assert response.status_code == 502 and "indexer" in response.json()["detail"]
        assert "private-indexer-token" not in response.text
    assert source.fetch_torrent_descriptor.await_count == 2
    torrent.add_torrent_data.assert_not_awaited()
    torrent.add_torrent.assert_not_awaited()


async def test_uncertain_submission_holds_issue_until_client_checked(
    client: AsyncClient, _db_factory: async_sessionmaker[AsyncSession], submission: AsyncMock
) -> None:
    from pullbox.ui.downloads_routes import build_download_queue_row_view

    pid, other = await _seed_pending_matches(_db_factory, count=2)
    submission.side_effect = [
        httpx.ReadTimeout("private-client-token"),
        httpx.Response(200, json={"nzo_ids": ["accepted"]}),
    ]
    url = f"/api/v1/intervention/{pid}/approve"
    response = await client.post(url)
    assert response.status_code == 502 and "Check" in response.json()["detail"]
    page = await client.get("/intervention")
    assert f"intervention-held-{pid}" in page.text
    record = (await client.get(f"/api/v1/intervention/{pid}")).json()
    assert "submission_hold" not in record["match_details"]
    assert f'intervention-approve-{pid}"' not in page.text
    assert (await client.get("/intervention/selection-ids")).json()["ids"] == [other]
    assert (await client.post(url)).status_code == 409
    bulk = await client.post("/api/v1/intervention/bulk-approve", json={"ids": [other]})
    assert bulk.json()["skipped"] == 1
    assert submission.await_count == 1
    async with _db_factory() as session:
        assert (await session.get_one(PendingMatch, pid)).status == "pending"
        held = (await session.scalars(select(DownloadHistory))).one()
        assert held.state == DownloadState.QUEUED and held.next_retry_at is None
        view = build_download_queue_row_view(held, None, None)
        assert f'href="/downloads?recovery={held.id}"' in page.text
        assert "Kept until resolved" in page.text
        assert view.primary_phase == "Needs review"
        assert "Clear the hold" in (view.status_detail or "")
    cancelled = await client.delete(f"/api/v1/downloads/{held.id}")
    assert cancelled.is_success
    async with _db_factory() as session:
        cleared = await session.get_one(DownloadHistory, held.id)
        assert cleared.recovery_history and len(cleared.recovery_history) == 1
        assert cleared.recovery_history[0]["action"] == "cleared"
        assert cleared.recovery_history[0]["reason"] == "user_cleared"
    assert f'intervention-approve-{pid}"' in (await client.get("/intervention")).text
    assert (await client.post(url)).status_code == 201
    assert submission.await_count == 2


@pytest.mark.parametrize("mode", ["history", "manual", "duplicate"])
async def test_reconcile_sab_approval_without_resending(
    client: AsyncClient,
    _db_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    from pullbox.models.client import DownloadClientConfig
    from pullbox.models.download import DownloadClientType
    from pullbox.tasks import download_task

    [pid] = await _seed_pending_matches(_db_factory, count=1)
    async with _db_factory.begin() as session:
        session.add(
            DownloadClientConfig(
                id=1,
                name="SAB",
                client_type=DownloadClientType.SABNZBD,
                url="http://localhost:8080",
            )
        )
        title = (await session.get_one(PendingMatch, pid)).release_title
    sab = SABnzbdClient("http://localhost:8080", "fixture")
    await sab.close()
    registry = ProviderRegistry()
    registry.register_download_client(1, sab)
    monkeypatch.setattr(
        "pullbox.composition.services.build_domain_download_service",
        AsyncMock(return_value=(DownloadService(registry, EventBus()), {})),
    )
    monkeypatch.setattr(download_task, "get_session_factory", lambda: _db_factory)
    monkeypatch.setattr(download_task, "_build_download_registry", AsyncMock(return_value=registry))
    monkeypatch.setattr(download_task, "_process_direct_retry_pending", AsyncMock(return_value=0))
    monkeypatch.setattr(download_task, "_last_recovery_check", 0)

    async def register(session: AsyncSession, target: ProviderRegistry) -> None:
        target.register_download_client(1, sab)

    monkeypatch.setattr("pullbox.composition.providers.register_download_clients", register)
    uploads: list[str] = []
    queue: list[dict[str, object]] = []
    history: list[dict[str, object]] = []

    async def transport(request: httpx.Request) -> httpx.Response:
        if request.url.host != "localhost":
            return httpx.Response(200, content=b"<nzb/>")
        action = request.url.params["mode"]
        if action == "addfile":
            assert request.url.params["nzbname"] == title
            filename = re.search(rb'filename="([^"]+)"', request.content)
            assert filename
            uploads.append(filename[1].decode())
            raise httpx.ReadTimeout("private-error")
        assert action in ("queue", "history")
        return httpx.Response(
            200, json={action: {"slots": queue if action == "queue" else history}}
        )

    async with AsyncClient(transport=httpx.MockTransport(transport)) as http:
        sab._client = http
        assert (await client.post(f"/api/v1/intervention/{pid}/approve")).status_code == 502
        assert len(uploads) == 1 and uploads[0] != title + ".nzb"
        history.append(
            {
                "nzo_id": "SABnzbd_nzo_first",
                "name": title,
                "status": "Completed",
                "bytes": 100000000,
                "storage": "/private/path",
                "nzb_name": uploads[0] if mode != "manual" else title + ".nzb",
            }
        )
        if mode == "duplicate":
            history.append({**history[0], "nzo_id": "SABnzbd_nzo_second"})
        await download_task.monitor_downloads()
        url = "/api/v1/downloads/1/client-matches"
        if mode != "history":
            async with _db_factory() as session:
                assert (await session.get_one(PendingMatch, pid)).status == "pending"
            queue.append({"nzo_id": "other", "filename": "Unrelated", "status": "Downloading"})
            result = await client.get(url)
            assert result.status_code == 200
            assert all(
                s not in result.text
                for s in ("private", "Unrelated", uploads[0], "indexer.example")
            )
            options = result.json()["matches"]
            assert len(options) == len(history)
            choice = {"choice": options[0]["choice"]}
            previous = history.pop(0)
            assert (await client.post(url, json=choice)).status_code == 409
            history.append(previous)
            assert (await client.post(url, json=choice)).is_success
            assert (await client.post(url, json=choice)).status_code == 409
        assert (await client.delete("/api/v1/downloads/1?hold_only=true")).status_code == 409
        async with _db_factory() as session:
            row = (await session.scalars(select(DownloadHistory))).one()
            assert row.state == DownloadState.SENT and row.external_id == "SABnzbd_nzo_first"
            assert row.recovery_history and len(row.recovery_history) == 1
            event = row.recovery_history[0]
            assert event["action"] == ("automatic" if mode == "history" else "manual")
            assert event["reason"] == ("title_only" if mode == "manual" else "submission_reference")
            assert set(event) == {"action", "reason", "at"}
            assert (await session.get_one(PendingMatch, pid)).status == "approved"
        assert len(uploads) == 1


async def test_review_explanations_in_queue_and_resolved_history(client, _db_factory):
    [pending_id] = await _seed_pending_matches(_db_factory, count=1)
    async with _db_factory.begin() as session:
        pending = await session.get(PendingMatch, pending_id)
        pending.match_details = {
            **pending.match_details,
            "review_reason": "Verify the requested edition.",
            "review_notes": ["The release lists 2010, not 2016.", "Verify the requested edition."],
            "size_warning": "Small for collection (18 MB)",
        }
    response = await client.get("/intervention?reason=size_warning")
    assert response.status_code == 200
    assert response.text.count("Verify the requested edition.") == 2
    assert response.text.count("The release lists 2010, not 2016.") == 1
    assert response.text.count("Small for collection (18 MB)") == 1
    async with _db_factory.begin() as session:
        pending = await session.get(PendingMatch, pending_id)
        pending.status = PendingMatchStatus.REJECTED
    history = await client.get(f"/htmx/intervention/history/{pending_id}/detail")
    assert history.status_code == 200
    assert history.text.count("Verify the requested edition.") == 1
    assert "The release lists 2010, not 2016." in history.text
    assert "Small for collection (18 MB)" in history.text


async def test_review_comparison_distinguishes_saved_search_from_legacy_rows(client, _db_factory):
    first, second = await _seed_pending_matches(_db_factory, count=2)
    async with _db_factory.begin() as session:
        pending = await session.get_one(PendingMatch, first)
        pending.match_details = {
            **pending.match_details,
            "comparison": {
                "series": {"expected": "Original name", "detected": "<script>Title</script>"},
                "issue": {"expected": "#1", "detected": ""},
                "year": {"expected": "2016", "detected": "2010", "note": "Different"},
            },
        }
    response = await client.get("/intervention")
    assert response.status_code == 200
    assert response.text.count("Expected") == response.text.count("Detected") == 2
    assert 'data-testid="intervention-comparison-' + str(second) + '"' in response.text
    assert (
        "Original name" in response.text and "&lt;script&gt;Title&lt;/script&gt;" in response.text
    )
    assert "<script>Title</script>" not in response.text
    assert "Not listed" in response.text and "Different" in response.text
    assert response.text.count("Current library values") == 1
    assert "Parsed issue / year" not in response.text


async def test_file_discovery_review_only_offers_the_retained_job(client, _db_factory):
    [pid] = await _seed_pending_matches(_db_factory, count=1)
    async with _db_factory.begin() as session:
        pending = await session.get_one(PendingMatch, pid)
        pending.match_details = {
            "source_kind": "client_file",
            "failure_class": "file_discovery",
            "download_id": 41,
            "review_reason": "Found 2 matching files for #8.",
        }
    response = await client.get("/intervention?tab=recovery")
    assert response.status_code == 200
    assert "Found 2 matching files for #8." in response.text
    assert "/post-processing?tab=history&amp;history_id=41" in response.text
    for action in ("approve", "retry-recovery"):
        assert f"/htmx/intervention/{pid}/{action}" not in response.text
    assert f"intervention-blocklist-{pid}" not in response.text


async def test_metadata_recovery_uses_named_icon_action(client, _db_factory):
    [pending_id] = await _seed_pending_matches(_db_factory, count=1)
    async with _db_factory.begin() as session:
        pending = await session.get(PendingMatch, pending_id)
        pending.match_details = {
            "source_kind": "direct",
            "failure_class": "post_process",
            "failure_code": "direct_metadata_review_required",
        }
    response = await client.get("/intervention?tab=recovery")
    assert response.status_code == 200
    button = re.search(
        rf'<button\b[^>]*data-testid="intervention-review-metadata-{pending_id}"[^>]*>.*?</button>',
        response.text,
        re.DOTALL,
    )
    assert button is not None
    markup = button.group()
    assert "downloads-action-btn" in markup
    assert 'aria-label="Review metadata"' in markup
    assert "intervention-comparison-" not in markup
    assert 'data-tip="Review metadata"' in markup
    assert "<svg " in markup and 'aria-hidden="true"' in markup
    assert not re.sub(r"<[^>]+>", "", markup).strip()
    assert f"$dispatch('review-direct-metadata', {{ pendingId: {pending_id} }})" in markup


@pytest.mark.parametrize("embedded_only", [False, True])
async def test_partial_issue_recovery_offers_replacement_not_metadata_review(
    client, _db_factory, embedded_only
):
    [pending_id] = await _seed_pending_matches(_db_factory, count=1)
    async with _db_factory.begin() as session:
        pending = await session.get(PendingMatch, pending_id)
        issue_id = pending.issue_id
        pending.release_title = (
            "Marvel Comics Presents 158.cbz"
            if embedded_only
            else "Marvel Comics Presents 158 B Story (1994) (digital)"
        )
        pending.match_details = {
            "source_kind": "direct",
            "failure_class": "post_process",
            "failure_code": "direct_metadata_review_required",
            "metadata_failure_code": "partial_issue" if embedded_only else None,
        }
    response = await client.get("/intervention?tab=recovery")
    assert response.status_code == 200
    assert "Incomplete copy: replacement needed" in response.text
    assert f'href="/issues/{issue_id}?replacement=search"' in response.text
    assert f'href="/issues/{issue_id}?replacement=import"' in response.text
    assert "Find complete copy" in response.text
    assert "Import replacement" in response.text
    assert f'data-testid="intervention-review-metadata-{pending_id}"' not in response.text
    assert "does not fix or delete the incomplete file" in response.text


@pytest.mark.parametrize("action", ["recheck", "retry", "cancel"])
async def test_airdcpp_recovery_actions_use_verified_queue_path(
    client, _db_factory, monkeypatch, action
):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from sqlalchemy import select

    from pullbox.models.airdcpp import AirDcppAcquisition
    from pullbox.models.download import DownloadState
    from pullbox.providers.airdcpp.contracts import AirDcppQueueFile
    from pullbox.providers.airdcpp.supervisor import AirDcppSupervisorState
    from pullbox.services.airdcpp_recovery import record_queue_recovery
    from tests.unit.test_airdcpp_queue_contracts import _queue_file_payload
    from tests.unit.test_airdcpp_reconciliation import _FakeApi, _seed

    cid, _, aid = await _seed(_db_factory, state=DownloadState.QUEUED, bundle_id=None)
    async with _db_factory() as session:
        a = await session.get(AirDcppAcquisition, aid)
        await session.refresh(a, ["download_history"])
        await record_queue_recovery(session, a, code="queue_lookup_failed", at=datetime.now(UTC))
        pending = await session.scalar(select(PendingMatch))
        pid = pending.id
        await session.commit()
    api = _FakeApi([[]], files=[AirDcppQueueFile.model_validate(_queue_file_payload())])
    supervisor = SimpleNamespace(state=AirDcppSupervisorState.READY, api_client=api)
    monkeypatch.setattr(
        "pullbox.composition.airdcpp.get_airdcpp_supervisor_registry",
        lambda: SimpleNamespace(get=lambda config: supervisor if config == cid else None),
    )
    response = await client.post(
        f"/htmx/intervention/{pid}/airdcpp/{action}", data={"protocol": "dc"}
    )
    assert response.status_code == 200
    assert f'data-testid="intervention-airdcpp-recheck-{pid}"' not in response.text
    async with _db_factory() as session:
        pending = await session.get(PendingMatch, pid)
        assert pending.status == (
            PendingMatchStatus.REJECTED if action == "cancel" else PendingMatchStatus.APPROVED
        )
    assert not api.create_calls


@pytest.mark.parametrize("failure_code", ["queue_lookup_failed", "queue_hash_mismatch"])
async def test_airdcpp_recovery_has_recheck_retry_cancel_not_direct_route_refresh(
    client, _db_factory, failure_code
):
    async with _db_factory() as session:
        series = Series(
            title="Queue recovery",
            sort_title="Queue recovery",
            year_start=2026,
            comicvine_id=987321,
            status=SeriesStatus.CONTINUING,
            series_type=SeriesType.STANDARD,
        )
        session.add(series)
        await session.flush()
        issue = Issue(
            series_id=series.id, comicvine_id=987322, issue_number=1, status=IssueStatus.DOWNLOADING
        )
        session.add(issue)
        await session.flush()
        pending = PendingMatch(
            issue_id=issue.id,
            release_title="Queue recovery 001.cbz",
            download_url="airdcpp-recovery://download/27",
            confidence="high",
            match_details={
                "source_kind": "dc",
                "provider_name": "AirDC++",
                "failure_class": "queue_confirmation",
                "failure_code": failure_code,
                "dc_download_id": 27,
            },
        )
        session.add(pending)
        await session.commit()
        pid = pending.id
    response = await client.get("/intervention?tab=recovery&protocol=dc")
    assert response.status_code == 200
    assert f"/htmx/intervention/{pid}/airdcpp/recheck" in response.text
    button = re.search(
        rf'<button[^>]*data-testid="intervention-airdcpp-recheck-{pid}"[^>]*>', response.text
    )
    assert button is not None
    assert "btn-ghost btn-sm whitespace-nowrap" in button.group(0)
    assert (f"/htmx/intervention/{pid}/airdcpp/retry" in response.text) == (
        failure_code == "queue_lookup_failed"
    )
    if failure_code == "queue_hash_mismatch":
        assert "TTH inconsistency" in response.text
    assert f"/htmx/intervention/{pid}/airdcpp/cancel" in response.text
    assert f"/htmx/intervention/{pid}/retry-recovery" not in response.text
    assert f'data-testid="intervention-reject-{pid}"' not in response.text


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
async def _api_key_header(
    _db_factory: async_sessionmaker[AsyncSession],
    seeded_user_password_hash: str,
) -> str:
    """Create a test user + API key, return the raw key string."""
    raw_key = "pb_k1_" + "b" * 64
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
    async with _db_factory() as session:
        user = User(
            username="interventionuiuser",
            password_hash=seeded_user_password_hash,
        )
        session.add(user)
        await session.flush()
        session.add(APIKey(user_id=user.id, key_hash=key_hash, name="intervention-ui-test"))
        await session.commit()
    return raw_key


@pytest.fixture
async def client(
    _db_factory: async_sessionmaker[AsyncSession],
    _api_key_header: str,
) -> AsyncGenerator[AsyncClient, None]:
    """HTTP client authenticated via API key."""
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
        headers={"X-Api-Key": _api_key_header},
    ) as ac:
        yield ac

    app.dependency_overrides.clear()
    reset_setup_cache()


async def _seed_pending_matches(
    factory: async_sessionmaker[AsyncSession],
    *,
    count: int = 3,
) -> list[int]:
    """Seed a series, issue, and pending matches. Returns list of pending match IDs."""
    async with factory() as session:
        series = Series(
            comicvine_id=99900,
            title="Batman",
            sort_title="Batman",
            year_start=2016,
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
            issue_number=1.0,
            title="Issue #1",
            status=IssueStatus.WANTED,
            issue_type=IssueType.ISSUE,
        )
        session.add(issue)
        await session.flush()

        pm_ids: list[int] = []
        for i in range(count):
            pm = PendingMatch(
                issue_id=issue.id,
                release_title=f"Batman 001 (2016) [Digital] Release{i}.cbz",
                download_url=f"https://indexer.example.com/dl/test{i}",
                is_torrent=False,
                file_size=100_000_000 + i * 1_000_000,
                confidence="medium",
                match_details={
                    "parsed_series": "Batman",
                    "parsed_issue": 1.0,
                    "parsed_year": 2016,
                    "series_similarity": 0.95,
                    "issue_match": True,
                    "year_match": True,
                    "type_match": True,
                    "indexer_name": "NZBgeek",
                    "age_days": 2,
                },
                status=PendingMatchStatus.PENDING,
            )
            session.add(pm)
            await session.flush()
            pm_ids.append(pm.id)

        await session.commit()
        return pm_ids


async def _seed_intervention_history(
    factory: async_sessionmaker[AsyncSession],
) -> list[int]:
    """Seed resolved intervention entries for history-tab coverage."""
    async with factory() as session:
        series = Series(
            comicvine_id=99901,
            title="Saga",
            sort_title="Saga",
            year_start=2012,
            status=SeriesStatus.CONTINUING,
            series_type=SeriesType.STANDARD,
            monitored=True,
            issue_count=3,
        )
        session.add(series)
        await session.flush()

        issue = Issue(
            series_id=series.id,
            comicvine_id=50002,
            issue_number=2.0,
            title="Issue #2",
            status=IssueStatus.WANTED,
            issue_type=IssueType.ISSUE,
        )
        session.add(issue)
        await session.flush()

        history_ids: list[int] = []
        rows = [
            (
                "Saga 002 (2012) [Digital] Approved.cbz",
                "high",
                False,
                PendingMatchStatus.APPROVED,
                None,
            ),
            (
                "Saga 002 (2012) [Digital] Rejected.cbz",
                "medium",
                True,
                PendingMatchStatus.REJECTED,
                "Wrong cover scan",
            ),
            (
                "Saga 002 (2012) [Digital] Expired.cbz",
                "low",
                False,
                PendingMatchStatus.EXPIRED,
                None,
            ),
        ]
        for idx, (title, confidence, is_torrent, status, rejection_reason) in enumerate(rows):
            match_details: dict[str, object] = {
                "parsed_series": "Saga",
                "parsed_issue": 2.0,
                "parsed_year": 2012,
                "series_similarity": 0.91 - (idx * 0.02),
                "series_match_type": "fuzzy" if idx < 2 else "exact",
                "issue_match": idx != 1,
                "year_match": idx != 2,
                "type_match": True,
                "indexer_name": f"Indexer {idx + 1}",
                "age_days": idx + 1,
            }
            if rejection_reason:
                match_details["rejection_reason"] = rejection_reason

            pm = PendingMatch(
                issue_id=issue.id,
                release_title=title,
                download_url=f"https://indexer.example.com/history/{idx}",
                is_torrent=is_torrent,
                file_size=90_000_000 + idx * 5_000_000,
                confidence=confidence,
                match_details=match_details,
                status=status,
            )
            session.add(pm)
            await session.flush()
            history_ids.append(pm.id)

        await session.commit()
        return history_ids


# ── Tests ──────────────────────────────────────────────────────────────


class TestInterventionUI:
    """Tests for the intervention queue UI page and HTMX endpoints."""

    @pytest.mark.asyncio
    async def test_page_renders(
        self,
        client: AsyncClient,
    ) -> None:
        """GET /intervention returns 200 with HTML containing page title."""
        resp = await client.get("/intervention")

        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        html = resp.text
        assert "Intervention Queue" in html

    @pytest.mark.asyncio
    async def test_empty_state(
        self,
        client: AsyncClient,
    ) -> None:
        """Empty queue shows 'No pending matches' message."""
        resp = await client.get("/intervention")

        assert resp.status_code == 200
        html = resp.text
        assert "No pending matches" in html

    @pytest.mark.asyncio
    async def test_htmx_approve(
        self,
        client: AsyncClient,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """POST /htmx/intervention/{id}/approve returns success partial."""
        pm_ids = await _seed_pending_matches(_db_factory, count=1)

        mock_download = MagicMock()
        mock_download.id = 42
        mock_download.issue_id = 1
        mock_download.title = "Batman 001 (2016) [Digital] Release0.cbz"
        mock_download.state = "sent"

        with (
            patch(
                "pullbox.composition.providers.build_registry",
                new_callable=AsyncMock,
                return_value=(MagicMock(), {}),
            ),
            patch(
                "pullbox.services.intervention_service.InterventionService.approve_match",
                new_callable=AsyncMock,
                return_value=mock_download,
            ),
        ):
            resp = await client.post(f"/htmx/intervention/{pm_ids[0]}/approve")

        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        html = resp.text
        assert "Approved" in html or "approved" in html

    @pytest.mark.asyncio
    async def test_htmx_reject(
        self,
        client: AsyncClient,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """POST /htmx/intervention/{id}/reject returns dismissed partial."""
        pm_ids = await _seed_pending_matches(_db_factory, count=1)

        resp = await client.post(f"/htmx/intervention/{pm_ids[0]}/reject")

        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        html = resp.text
        assert "Rejected" in html or "rejected" in html

    @pytest.mark.asyncio
    async def test_queue_list_renders_cards(
        self,
        client: AsyncClient,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """GET /htmx/intervention/list returns HTML with pending match cards."""
        await _seed_pending_matches(_db_factory, count=2)

        resp = await client.get("/htmx/intervention/list")

        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        html = resp.text
        assert "Batman 001 (2016)" in html
        assert "NZBgeek" in html
        assert 'aria-label="Reject match"' in html
        assert 'aria-label="Blocklist release"' in html
        assert "Blocklist release?" in html

    @pytest.mark.asyncio
    async def test_count_badge(
        self,
        client: AsyncClient,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """GET /htmx/intervention/count returns badge HTML with count."""
        await _seed_pending_matches(_db_factory, count=3)

        resp = await client.get("/htmx/intervention/count")

        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        html = resp.text
        assert "3" in html


# ── Direct handler unit tests (coverage supplement) ───────────────────


def _mock_request() -> MagicMock:
    """Build a mock Starlette Request good enough for _ctx() and templates."""
    req = MagicMock(spec=["state", "url", "base_url", "headers", "query_params"])
    req.state = MagicMock()
    req.state.csrf_token = "fake-csrf"
    req.url = MagicMock()
    req.url.path = "/intervention"
    req.base_url = "http://testserver/"
    req.headers = {}
    req.query_params = {}
    return req


class TestHandlersDirect:
    """Direct handler tests for UI intervention routes — bypasses ASGI transport."""

    @pytest.mark.asyncio
    async def test_intervention_page_empty(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """intervention_page with no pending matches returns HTML with empty state."""
        from pullbox.ui.routes import intervention_page

        async with _db_factory() as session:
            resp = await intervention_page(
                request=_mock_request(),
                user=MagicMock(),
                session=session,
            )

        assert resp.status_code == 200
        body = resp.body.decode()
        assert "Intervention Queue" in body
        assert "No pending matches" in body
        assert 'class="downloads-table-wrap"' in body
        assert re.search(
            r'data-testid="intervention-select-mode-toggle"[^>]*\sdisabled(?:\s|>|=)', body
        )

    @pytest.mark.asyncio
    async def test_intervention_page_with_matches(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """intervention_page with seeded data renders match cards."""
        from pullbox.ui.routes import intervention_page

        await _seed_pending_matches(_db_factory, count=2)

        async with _db_factory() as session:
            resp = await intervention_page(
                request=_mock_request(),
                user=MagicMock(),
                session=session,
            )

        assert resp.status_code == 200
        body = resp.body.decode()
        assert "Batman 001 (2016)" in body
        assert "NZBgeek" in body
        assert re.search(
            r'<a\s+href="/issues/\d+"\s+hx-boost="false"\s+class="downloads-issue-link">',
            body,
        )
        assert ":data-intervention-bulk-busy=\"bulkActionBusy ? 'true' : 'false'\"" in body
        assert "@htmx:before-request=\"bulkActionBusy = 'approve'\"" in body
        assert "@htmx:before-request=\"bulkActionBusy = 'reject'\"" in body
        assert "Approving..." in body
        assert "Rejecting..." in body
        assert ':disabled="bulkActionBusy || selectedIds.length === 0"' in body
        assert "handleSelectionClick" in body
        assert "$event.shiftKey" in body
        assert "$event.metaKey || $event.ctrlKey" in body
        assert not re.search(
            r'data-testid="intervention-select-mode-toggle"[^>]*\sdisabled(?:\s|>|=)', body
        )

    @pytest.mark.asyncio
    async def test_intervention_page_paginates_at_25_rows(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """intervention_page paginates pending matches in 25-row pages."""
        from pullbox.ui.routes import intervention_page

        await _seed_pending_matches(_db_factory, count=30)

        async with _db_factory() as session:
            first_page = await intervention_page(
                request=_mock_request(),
                user=MagicMock(),
                session=session,
            )
            second_page = await intervention_page(
                request=_mock_request(),
                user=MagicMock(),
                session=session,
                page=2,
            )

        first_body = first_page.body.decode()
        second_body = second_page.body.decode()

        assert len(re.findall(r'data-testid="intervention-item-\d+"', first_body)) == 25
        assert 'hx-swap="outerHTML"' in first_body
        assert "show:window:top" not in first_body
        assert 'data-testid="intervention-footer-dock"' in first_body
        assert 'id="pagination-next"' in first_body
        assert len(re.findall(r'data-testid="intervention-item-\d+"', second_body)) == 5
        assert 'id="pagination-prev"' in second_body

    @pytest.mark.asyncio
    async def test_intervention_selection_ids_returns_all_matching_rows(
        self,
        client: AsyncClient,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Selection endpoint returns all queue ids matching the current filters."""
        await _seed_pending_matches(_db_factory, count=30)

        resp = await client.get("/intervention/selection-ids")

        assert resp.status_code == 200
        payload = resp.json()
        assert payload["total"] == 30
        assert len(payload["ids"]) == 30

    def test_intervention_selection_state_is_not_pruned_to_visible_page(self) -> None:
        """Pagination should not discard off-page intervention selections."""
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text(encoding="utf-8")

        prune_body = re.search(
            r"pruneSelection: function \(\) \{(?P<body>.*?)\n    removeSelection:",
            script,
            flags=re.DOTALL,
        )
        assert prune_body is not None
        assert "visibleIds.indexOf(id)" not in prune_body.group("body")
        assert "selectedIds = this.selectedIds.filter" not in prune_body.group("body")
        assert "visibleIds.every" in script

    @pytest.mark.asyncio
    async def test_intervention_page_history_tab_renders_standard_table(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """history tab renders the standard history table contract."""
        from pullbox.ui.routes import intervention_page

        await _seed_intervention_history(_db_factory)

        async with _db_factory() as session:
            resp = await intervention_page(
                request=_mock_request(),
                user=MagicMock(),
                session=session,
                tab="history",
            )

        assert resp.status_code == 200
        body = resp.body.decode()
        assert 'data-testid="intervention-tabs"' in body
        assert 'data-testid="intervention-history-panel"' in body
        assert 'data-testid="intervention-history-table"' in body
        assert 'hx-get="/htmx/intervention/history/' in body
        assert 'hx-trigger="pullbox-intervention-history-detail-' in body
        assert "pbToggleLazyTableDetail($el, detailRowId," in body
        assert "detailRowId: 'intervention-history-detail-row-" in body
        assert "pbLazyTableDetailAfterRequest" in body
        assert 'aria-expanded="false"' in body
        assert 'data-testid="intervention-history-detail-content"' not in body
        assert "Wrong cover scan" not in body
        assert 'class="table-detail-row"' not in body
        assert re.search(
            r'<a\s+href="/issues/\d+"\s+hx-boost="false"\s+class="downloads-issue-link">',
            body,
        )
        assert "Approved" in body
        assert "Rejected" in body
        assert "Expired" in body
        assert 'data-testid="intervention-history-clear"' in body
        assert 'data-testid="intervention-history-toolbar"' in body
        assert 'class="series-toolbar-frame downloads-history-toolbar"' in body
        assert "m7.5 0v-.916c0-1.18-.91-2.164-2.09-2.201" in body

    @pytest.mark.asyncio
    async def test_intervention_queue_renders_direct_artifact_match_details(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Direct artifact review shows parsed evidence and the selected host."""
        from pullbox.ui.routes import intervention_page

        pending_ids = await _seed_pending_matches(_db_factory, count=1)
        async with _db_factory() as session:
            pending = await session.get(PendingMatch, pending_ids[0])
            assert pending is not None
            pending.match_details = {
                "source_kind": "direct",
                "provider_identity": "pullbox.getcomics",
                "provider_name": "pullbox.getcomics",
                "artifact_host_kind": "datanodes",
                "parsed_series": "Murder Drones",
                "parsed_issue": "4",
                "parsed_year": 2026,
                "series_match_type": "exact",
            }
            await session.commit()

        async with _db_factory() as session:
            response = await intervention_page(
                request=_mock_request(),
                user=MagicMock(),
                session=session,
                tab="queue",
            )

        assert response.status_code == 200
        body = response.body.decode()
        assert "GetComics via DataNodes · Direct" in body
        assert "Murder Drones" in body
        assert "#4" in body
        assert "2026" in body

    @pytest.mark.asyncio
    async def test_intervention_recovery_tab_renders_recovery_actions(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Failed direct routes are actionable without mislabeling them as a bad match."""
        from pullbox.ui.routes import intervention_page

        pending_ids = await _seed_pending_matches(_db_factory, count=1)
        async with _db_factory() as session:
            pending = await session.get(PendingMatch, pending_ids[0])
            assert pending is not None
            pending.match_details = {
                "source_kind": "direct",
                "provider_identity": "pullbox.getcomics",
                "provider_name": "pullbox.getcomics",
                "artifact_host_kind": "mega",
                "failure_class": "permanent_mirror",
                "failure_code": "provider_mirror_changed",
                "series_match_type": "exact",
            }
            await session.commit()

        async with _db_factory() as session:
            response = await intervention_page(
                request=_mock_request(),
                user=MagicMock(),
                session=session,
                tab="recovery",
            )

        body = response.body.decode()
        assert 'data-testid="intervention-tab-recovery"' in body
        assert "MEGA mirror is no longer available" in body
        assert 'data-testid="intervention-retry-recovery-' in body
        assert 'data-tip="Dismiss recovery"' in body
        assert 'data-tip="Approve"' not in body
        assert "bulkActionsEnabled: false" in body
        assert re.search(
            r'data-testid="intervention-select-mode-toggle"[^>]*\sdisabled(?:\s|>|=)', body
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("overrideable", [True, False])
    @pytest.mark.parametrize("legacy", [True, False])
    async def test_retained_size_recovery_offers_approval_not_another_download(
        self, _db_factory, overrideable, legacy
    ) -> None:
        from pullbox.ui.routes import intervention_page

        [pending_id] = await _seed_pending_matches(_db_factory, count=1)
        async with _db_factory() as session:
            pending = await session.get(PendingMatch, pending_id)
            pending.match_details = {
                "source_kind": "direct",
                **({} if legacy else {"failure_class": "safety"}),
                "failure_code": "artifact_resource_safety_review",
                "safety_block": {
                    "kind": "archive_decompressed_size",
                    "overrideable": overrideable,
                    "reason": (
                        "Archive decompressed size (3,340,633,597 bytes) "
                        "exceeds limit (2,097,152,000 bytes)"
                    ),
                },
            }
            await session.commit()
            response = await intervention_page(
                request=_mock_request(), user=MagicMock(), session=session, tab="recovery"
            )
        body = response.body.decode()
        assert "Downloaded file needs size approval" in body
        assert "3,340,633,597 bytes" in body and "2,097,152,000 bytes" in body
        assert "Download route needs recovery" not in body
        assert f"intervention-retry-recovery-{pending_id}" not in body
        assert ("Allow and continue" in body) is overrideable
        if overrideable:
            assert "No new download" in body
            assert f'hx-post="/htmx/intervention/{pending_id}/approve"' in body

    async def test_retained_pack_recovery_offers_retry_import_not_download_routes(
        self, _db_factory
    ):
        from pullbox.ui.routes import intervention_page

        [pending_id] = await _seed_pending_matches(_db_factory, count=1)
        async with _db_factory() as session:
            pending = await session.get(PendingMatch, pending_id)
            pending.match_details = {
                "source_kind": "direct",
                "failure_class": "post_process",
                "failure_code": "direct_pack_ambiguous_issue",
                "pack_review_reason": "More than one file matches issue 3.",
            }
            await session.commit()
            response = await intervention_page(
                request=_mock_request(), user=MagicMock(), session=session, tab="recovery"
            )
        body = response.body.decode()
        assert "Downloaded pack needs issue review" in body
        assert "More than one file matches issue 3" in body
        assert "Retry import" in body and "No new download" in body
        assert f'hx-post="/htmx/intervention/{pending_id}/approve"' in body
        assert "Download route needs recovery" not in body
        assert f"intervention-retry-recovery-{pending_id}" not in body

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "failure", ["artifact_resource_safety_review", "direct_pack_ambiguous_issue"]
    )
    async def test_size_approval_keeps_recovery_tab_and_truthful_success(
        self, _db_factory, failure
    ):
        from pullbox.ui.routes import htmx_intervention_approve

        [pending_id] = await _seed_pending_matches(_db_factory, count=1)
        async with _db_factory() as session:
            pending = await session.get(PendingMatch, pending_id)
            pending.match_details = {
                "source_kind": "direct",
                "direct_attempt_id": 44,
                "failure_code": failure,
                "failure_class": "safety",
            }
            await session.commit()
            request = _mock_request()
            request.headers = {"HX-Target": "intervention-queue-results"}
            with patch(
                "pullbox.services.intervention_service.InterventionService.approve_match",
                new_callable=AsyncMock,
            ):
                response = await htmx_intervention_approve(
                    request=request, pending_id=pending_id, user=MagicMock(), session=session
                )
        body = response.body.decode()
        assert 'value="recovery"' in body
        assert "retained file" in response.headers.get("HX-Trigger", "").lower()

    @pytest.mark.asyncio
    async def test_size_approval_reports_missing_file_without_download_error(self, _db_factory):
        from pullbox.services.direct_artifact_quarantine import DirectArtifactValidationError
        from pullbox.ui.routes import htmx_intervention_approve

        [pending_id] = await _seed_pending_matches(_db_factory, count=1)
        async with _db_factory() as session:
            pending = await session.get(PendingMatch, pending_id)
            pending.match_details = {
                "source_kind": "direct",
                "direct_attempt_id": 44,
                "failure_code": "artifact_resource_safety_review",
            }
            await session.commit()
            with patch(
                "pullbox.services.intervention_service.InterventionService.approve_match",
                side_effect=DirectArtifactValidationError(
                    code="artifact_quarantine_missing",
                    message="The retained file is missing. Restore it before approving.",
                ),
            ):
                response = await htmx_intervention_approve(
                    request=_mock_request(),
                    pending_id=pending_id,
                    user=MagicMock(),
                    session=session,
                )
        assert "The retained file is missing" in response.body.decode()
        assert "Failed to queue" not in response.body.decode()

    def test_intervention_selection_controller_respects_recovery_bulk_action_lock(self) -> None:
        """Recovery rows must never enter the generic approve/reject bulk flow."""
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text(encoding="utf-8")

        can_enter_body = re.search(
            r"canEnterSelectMode: function \(\) \{(?P<body>.*?)\n    \},",
            script,
            flags=re.DOTALL,
        )
        assert can_enter_body is not None
        assert "this.bulkActionsEnabled" in can_enter_body.group("body")

    @pytest.mark.asyncio
    async def test_intervention_history_detail_loads_only_on_expand(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """History detail route renders the deferred review cards."""
        from pullbox.ui.routes import htmx_intervention_history_detail

        history_ids = await _seed_intervention_history(_db_factory)

        async with _db_factory() as session:
            resp = await htmx_intervention_history_detail(
                request=_mock_request(),
                pending_id=history_ids[1],
                user=MagicMock(),
                session=session,
            )

        assert resp.status_code == 200
        body = resp.body.decode()
        assert f'id="intervention-history-detail-row-{history_ids[1]}"' in body
        assert 'data-testid="intervention-history-detail-content"' in body
        assert "Wrong cover scan" in body
        assert "Review" in body

    @pytest.mark.asyncio
    async def test_htmx_content_history_tab_returns_oob_bundle(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """HTMX content refresh returns content plus the footer-dock OOB update."""
        from pullbox.ui.routes import htmx_intervention_content

        await _seed_intervention_history(_db_factory)

        async with _db_factory() as session:
            resp = await htmx_intervention_content(
                request=_mock_request(),
                user=MagicMock(),
                session=session,
                tab="history",
            )

        assert resp.status_code == 200
        body = resp.body.decode()
        assert 'data-testid="intervention-page"' in body
        assert 'data-testid="intervention-tabs"' in body
        assert 'id="page-footer-dock"' in body
        assert 'hx-swap-oob="innerHTML"' in body

    @pytest.mark.asyncio
    async def test_htmx_list_empty(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """htmx_intervention_list with no data returns empty-state partial."""
        from pullbox.ui.routes import htmx_intervention_list

        async with _db_factory() as session:
            resp = await htmx_intervention_list(
                request=_mock_request(),
                user=MagicMock(),
                session=session,
            )

        assert resp.status_code == 200
        body = resp.body.decode()
        assert "No pending matches" in body
        assert 'class="downloads-table-wrap"' in body

    @pytest.mark.asyncio
    async def test_htmx_list_with_matches(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """htmx_intervention_list renders cards for seeded matches."""
        from pullbox.ui.routes import htmx_intervention_list

        await _seed_pending_matches(_db_factory, count=2)

        async with _db_factory() as session:
            resp = await htmx_intervention_list(
                request=_mock_request(),
                user=MagicMock(),
                session=session,
            )

        assert resp.status_code == 200
        body = resp.body.decode()
        assert "Batman 001 (2016)" in body
        assert "Medium" in body

    @pytest.mark.asyncio
    async def test_htmx_count_zero(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """htmx_intervention_count returns hidden badge when no pending matches."""
        from pullbox.ui.routes import htmx_intervention_count

        async with _db_factory() as session:
            resp = await htmx_intervention_count(
                request=_mock_request(),
                user=MagicMock(),
                session=session,
            )

        assert resp.status_code == 200
        body = resp.body.decode()
        assert 'data-sidebar-count="0"' in body
        assert "opacity-0" in body
        assert 'aria-hidden="true"' in body

    @pytest.mark.asyncio
    async def test_htmx_count_nonzero(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """htmx_intervention_count returns badge HTML with count."""
        from pullbox.ui.routes import htmx_intervention_count

        await _seed_pending_matches(_db_factory, count=3)

        async with _db_factory() as session:
            resp = await htmx_intervention_count(
                request=_mock_request(),
                user=MagicMock(),
                session=session,
            )

        assert resp.status_code == 200
        body = resp.body.decode()
        assert "3" in body
        assert "count-badge-warning" in body

    @pytest.mark.asyncio
    async def test_htmx_approve_success(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """htmx_intervention_approve returns success HTML on approval."""
        from pullbox.ui.routes import htmx_intervention_approve

        pm_ids = await _seed_pending_matches(_db_factory, count=1)

        mock_download = MagicMock()
        mock_download.id = 42
        mock_download.issue_id = 1
        mock_download.title = "Batman 001 (2016) [Digital] Release0.cbz"
        mock_download.state = "sent"

        async with _db_factory() as session:
            with (
                patch(
                    "pullbox.composition.providers.build_registry",
                    new_callable=AsyncMock,
                    return_value=(MagicMock(), {}),
                ),
                patch(
                    "pullbox.services.intervention_service.InterventionService.approve_match",
                    new_callable=AsyncMock,
                    return_value=mock_download,
                ),
            ):
                resp = await htmx_intervention_approve(
                    request=_mock_request(),
                    pending_id=pm_ids[0],
                    user=MagicMock(),
                    session=session,
                )

        assert resp.status_code == 200
        body = resp.body.decode()
        assert "Approved" in body
        assert 'data-testid="intervention-item-result-' in body

    @pytest.mark.asyncio
    async def test_htmx_approve_not_found(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """htmx_intervention_approve returns 404 for missing pending match."""
        from pullbox.ui.routes import htmx_intervention_approve

        async with _db_factory() as session:
            resp = await htmx_intervention_approve(
                request=_mock_request(),
                pending_id=99999,
                user=MagicMock(),
                session=session,
            )

        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_htmx_approve_no_clients(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """htmx_intervention_approve returns error when no download clients."""
        from pullbox.ui.routes import htmx_intervention_approve

        pm_ids = await _seed_pending_matches(_db_factory, count=1)

        async with _db_factory() as session:
            with patch(
                "pullbox.composition.providers.build_registry",
                new_callable=AsyncMock,
                return_value=None,
            ):
                resp = await htmx_intervention_approve(
                    request=_mock_request(),
                    pending_id=pm_ids[0],
                    user=MagicMock(),
                    session=session,
                )

        assert resp.status_code == 200
        body = resp.body.decode()
        assert "No download clients are configured" in body
        assert "Could Not Approve" in body

    @pytest.mark.asyncio
    async def test_htmx_approve_direct_without_download_clients(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Direct review approval reaches its adapter without legacy clients."""
        from pullbox.ui.routes import htmx_intervention_approve

        pm_ids = await _seed_pending_matches(_db_factory, count=1)
        async with _db_factory() as session:
            pending = await session.get(PendingMatch, pm_ids[0])
            assert pending is not None
            pending.download_url = "pullbox-direct://attempt/17"
            pending.match_details = {
                "source_kind": "direct",
                "direct_attempt_id": 17,
                "provider_name": "GetComics",
            }
            await session.commit()

        async with _db_factory() as session:
            with (
                patch(
                    "pullbox.composition.services.build_domain_download_service",
                    new_callable=AsyncMock,
                ) as build_download,
                patch(
                    "pullbox.services.intervention_service.InterventionService.approve_match",
                    new_callable=AsyncMock,
                ) as approve,
            ):
                response = await htmx_intervention_approve(
                    request=_mock_request(),
                    pending_id=pm_ids[0],
                    user=MagicMock(),
                    session=session,
                )

        assert response.status_code == 200
        assert "Approved" in response.body.decode()
        build_download.assert_not_awaited()
        approve.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_htmx_direct_candidate_not_found_returns_actionable_message(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Unavailable direct candidates explain that a new search is required."""
        from pullbox.services.direct_acquisition_planner_service import (
            DirectAcquisitionPlanningError,
        )
        from pullbox.ui.routes import htmx_intervention_approve

        pm_ids = await _seed_pending_matches(_db_factory, count=1)
        async with _db_factory() as session:
            pending = await session.get(PendingMatch, pm_ids[0])
            assert pending is not None
            pending.download_url = "pullbox-direct://attempt/17"
            pending.match_details = {
                "source_kind": "direct",
                "direct_attempt_id": 17,
                "provider_name": "Anna's Archive",
            }
            await session.commit()

        async with _db_factory() as session:
            with patch(
                "pullbox.services.intervention_service.InterventionService.approve_match",
                new_callable=AsyncMock,
                side_effect=DirectAcquisitionPlanningError(
                    "candidate_not_found",
                    "Candidate unavailable.",
                    intervention=False,
                ),
            ):
                response = await htmx_intervention_approve(
                    request=_mock_request(),
                    pending_id=pm_ids[0],
                    user=MagicMock(),
                    session=session,
                )

        body = response.body.decode()
        assert "Anna&#39;s Archive" in body
        assert "removed from the queue" in body
        assert "run a new search" in body
        assert "Failed to queue" not in body

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("code", "fragment"),
        [
            ("no_eligible_complete_plan", "complete, eligible download route"),
            ("artifact_coverage_unverified", "which issues are included"),
        ],
    )
    async def test_htmx_direct_incomplete_plan_does_not_blame_provider_configuration(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
        code: str,
        fragment: str,
    ) -> None:
        """Incomplete artifact coverage reports the safe-planning failure accurately."""
        from pullbox.services.direct_acquisition_planner_service import (
            DirectAcquisitionPlanningError,
        )
        from pullbox.ui.routes import htmx_intervention_approve

        pm_ids = await _seed_pending_matches(_db_factory, count=1)
        async with _db_factory() as session:
            pending = await session.get(PendingMatch, pm_ids[0])
            assert pending is not None
            pending.download_url = "pullbox-direct://attempt/17"
            pending.match_details = {
                "source_kind": "direct",
                "direct_attempt_id": 17,
                "provider_name": "GetComics",
            }
            await session.commit()

        async with _db_factory() as session:
            with patch(
                "pullbox.services.intervention_service.InterventionService.approve_match",
                new_callable=AsyncMock,
                side_effect=DirectAcquisitionPlanningError(
                    code,
                    "No enabled artifact route completely covers this issue.",
                ),
            ):
                response = await htmx_intervention_approve(
                    request=_mock_request(),
                    pending_id=pm_ids[0],
                    user=MagicMock(),
                    session=session,
                )

        body = response.body.decode()
        assert fragment in body
        assert "provider configuration" not in body
        if code == "artifact_coverage_unverified":
            assert "artifact-host settings" not in body
            assert "No download was started" in body

    @pytest.mark.asyncio
    async def test_htmx_approve_service_error(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """htmx_intervention_approve returns error HTML when service raises."""
        from pullbox.ui.routes import htmx_intervention_approve

        pm_ids = await _seed_pending_matches(_db_factory, count=1)

        async with _db_factory() as session:
            with (
                patch(
                    "pullbox.composition.providers.build_registry",
                    new_callable=AsyncMock,
                    return_value=(MagicMock(), {}),
                ),
                patch(
                    "pullbox.services.intervention_service.InterventionService.approve_match",
                    new_callable=AsyncMock,
                    side_effect=ValueError("Match not pending"),
                ),
            ):
                resp = await htmx_intervention_approve(
                    request=_mock_request(),
                    pending_id=pm_ids[0],
                    user=MagicMock(),
                    session=session,
                )

        assert resp.status_code == 200
        body = resp.body.decode()
        assert "Could Not Approve" in body
        assert "Failed to send this release" in body

    @pytest.mark.asyncio
    async def test_htmx_reject_success(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """htmx_intervention_reject returns dismissed HTML on rejection."""
        from pullbox.ui.routes import htmx_intervention_reject

        pm_ids = await _seed_pending_matches(_db_factory, count=1)

        async with _db_factory() as session:
            resp = await htmx_intervention_reject(
                request=_mock_request(),
                pending_id=pm_ids[0],
                user=MagicMock(),
                session=session,
            )

        assert resp.status_code == 200
        body = resp.body.decode()
        assert "Rejected" in body
        assert 'data-testid="intervention-item-result-' in body
        assert "this issue only" in body
        assert "added to the blocklist" not in body

    @pytest.mark.asyncio
    async def test_htmx_reject_failed_direct_review_reports_dismissal(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """A stale failed direct review is dismissed without claiming it was blocklisted."""
        from pullbox.ui.routes import htmx_intervention_reject

        pm_ids = await _seed_pending_matches(_db_factory, count=1)
        with patch(
            "pullbox.services.intervention_service.InterventionService.reject_match",
            new_callable=AsyncMock,
            return_value=False,
        ):
            async with _db_factory() as session:
                resp = await htmx_intervention_reject(
                    request=_mock_request(),
                    pending_id=pm_ids[0],
                    user=MagicMock(),
                    session=session,
                )

        assert resp.status_code == 200
        body = resp.body.decode()
        assert "Dismissed" in body
        assert "without blocklisting" in body
        assert "added to the blocklist" not in body

    @pytest.mark.asyncio
    async def test_htmx_reject_queue_refresh_sets_blocklist_toast(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Queue refresh reject path emits the blocklist success toast."""
        from pullbox.ui.routes import htmx_intervention_reject

        pm_ids = await _seed_pending_matches(_db_factory, count=1)
        req = _mock_request()
        req.headers = {"HX-Target": "intervention-queue-results"}
        req.form = AsyncMock(return_value={"blocklist": "true"})

        async with _db_factory() as session:
            resp = await htmx_intervention_reject(
                request=req,
                pending_id=pm_ids[0],
                user=MagicMock(),
                session=session,
            )

        assert resp.status_code == 200
        assert "No pending matches" in resp.body.decode()
        trigger = json.loads(resp.headers["HX-Trigger"])
        assert trigger == {
            "toast": {
                "message": "Release rejected and added to the blocklist.",
                "level": "success",
            }
        }

    @pytest.mark.asyncio
    async def test_htmx_reject_not_found(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """htmx_intervention_reject returns 404 for missing pending match."""
        from pullbox.ui.routes import htmx_intervention_reject

        async with _db_factory() as session:
            resp = await htmx_intervention_reject(
                request=_mock_request(),
                pending_id=99999,
                user=MagicMock(),
                session=session,
            )

        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_htmx_reject_already_resolved(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """htmx_intervention_reject returns 404 when reject_match raises ValueError."""
        from pullbox.ui.routes import htmx_intervention_reject

        pm_ids = await _seed_pending_matches(_db_factory, count=1)

        async with _db_factory() as session:
            with patch(
                "pullbox.services.intervention_service.InterventionService.reject_match",
                new_callable=AsyncMock,
                side_effect=ValueError("Not pending"),
            ):
                resp = await htmx_intervention_reject(
                    request=_mock_request(),
                    pending_id=pm_ids[0],
                    user=MagicMock(),
                    session=session,
                )

        assert resp.status_code == 404


class TestBulkActionsUI:
    """Tests for bulk approve/reject HTMX endpoints."""

    async def test_mixed_approval_explains_each_exception(self, client, _db_factory):
        from pullbox.services.direct_acquisition_planner_service import (
            DirectAcquisitionPlanningError,
        )
        from pullbox.services.intervention_policy import InterventionConflictError

        ids = await _seed_pending_matches(_db_factory, count=4)
        with (
            patch("pullbox.composition.services.build_domain_download_service", return_value=None),
            patch(
                "pullbox.services.intervention_service.InterventionService.approve_match",
                side_effect=[
                    MagicMock(),
                    InterventionConflictError("This issue is already owned. Check Issue Details."),
                    RuntimeError("private-client-token"),
                    DirectAcquisitionPlanningError("artifact_coverage_unverified", "raw message"),
                ],
            ),
        ):
            response = await client.post(
                "/htmx/intervention/bulk-approve",
                headers={"HX-Target": "intervention-queue-results"},
                data={"ids": ",".join(map(str, ids)), "search": "Batman"},
            )
        assert response.status_code == 200
        assert 'data-testid="intervention-bulk-feedback"' in response.text
        feedback = response.text.split('data-testid="intervention-bulk-feedback"')[1].split(
            "</section>"
        )[0]
        assert re.search(r'href="/issues/\d+"[^>]*>Batman #1</a>', feedback)
        assert (
            "1 approved" in response.text
            and "2 skipped" in response.text
            and "1 failed" in response.text
        )
        assert "already owned" in response.text and "Check Downloads" in response.text
        assert "coverage" in response.text and "individually" in response.text
        assert "private-client-token" not in response.text and "raw message" not in response.text
        assert "search=Batman" in response.text
        assert 'id="intervention-queue-results"' in response.text
        assert 'id="intervention-tabs"' in response.text
        assert 'id="sidebar-badge-intervention"' in response.text
        assert json.loads(response.headers["HX-Trigger"])["toast"]["level"] == "warning"

    async def test_invalid_bulk_context_does_not_act_before_validation(self, client, _db_factory):
        [pending_id] = await _seed_pending_matches(_db_factory, count=1)
        for data in ({"ids": str(pending_id), "page": "invalid"}, {"ids": f"{pending_id},bad-id"}):
            response = await client.post("/htmx/intervention/bulk-reject", data=data)
            assert response.status_code == 400
        async with _db_factory() as session:
            assert (
                await session.get_one(PendingMatch, pending_id)
            ).status == PendingMatchStatus.PENDING

    async def test_rejection_history_keeps_original_comparison_and_scope(self, client, _db_factory):
        reject, block, expired = await _seed_pending_matches(_db_factory, count=3)
        async with _db_factory.begin() as session:
            row = await session.get_one(PendingMatch, reject)
            row.match_details = {
                **row.match_details,
                "comparison": {
                    "series": {"expected": "Original title", "detected": "<script>Title</script>"}
                },
            }
            stale = await session.get_one(PendingMatch, expired)
            stale.status = PendingMatchStatus.EXPIRED
            stale.match_details = {
                **stale.match_details,
                "resolution_reason": "candidate_not_found",
            }
        response = await client.post(
            "/htmx/intervention/bulk-reject", data={"ids": f"{reject},{expired}"}
        )
        assert "1 rejected" in response.text and "1 skipped" in response.text
        assert "Release2.cbz" in response.text and "History" in response.text
        assert json.loads(response.headers["HX-Trigger"])["toast"]["level"] == "warning"
        await client.post(f"/htmx/intervention/{block}/reject", data={"blocklist": "true"})
        detail = await client.get(f"/htmx/intervention/history/{reject}/detail")
        assert "Rejected for this issue" in detail.text
        assert "Needs review" not in detail.text
        assert "Original title" in detail.text and "&lt;script&gt;Title" in detail.text
        assert "Find another result" not in detail.text and "<form" not in detail.text
        legacy = await client.get(f"/htmx/intervention/history/{block}/detail")
        assert "Release blocklisted" in legacy.text and "No comparison was saved" in legacy.text
        assert "Expected" not in legacy.text
        gone = await client.get(f"/htmx/intervention/history/{expired}/detail")
        assert "no longer available" in gone.text and "review window" not in gone.text
        for outcome, included, excluded in [
            ("match_rejected", reject, block),
            ("release_blocklisted", block, reject),
        ]:
            history = await client.get(f"/intervention?tab=history&outcome={outcome}")
            assert f'id="intervention-history-item-{included}"' in history.text
            assert f'id="intervention-history-item-{excluded}"' not in history.text

    @pytest.mark.asyncio
    async def test_bulk_approve_htmx(
        self,
        client: AsyncClient,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """POST /htmx/intervention/bulk-approve returns refreshed list."""
        pm_ids = await _seed_pending_matches(_db_factory, count=2)

        mock_download = MagicMock()
        mock_download.id = 42
        mock_download.issue_id = 1
        mock_download.title = "Batman 001 (2016) [Digital] Release0.cbz"
        mock_download.state = "sent"

        with (
            patch(
                "pullbox.composition.providers.build_registry",
                new_callable=AsyncMock,
                return_value=(MagicMock(), {}),
            ),
            patch(
                "pullbox.services.intervention_service.InterventionService.approve_match",
                new_callable=AsyncMock,
                return_value=mock_download,
            ),
        ):
            resp = await client.post(
                "/htmx/intervention/bulk-approve",
                data={"ids": ",".join(str(i) for i in pm_ids)},
            )

        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        html = resp.text
        assert 'data-testid="intervention-page"' in html
        assert 'data-testid="intervention-list"' in html

    @pytest.mark.asyncio
    async def test_bulk_reject_htmx(
        self,
        client: AsyncClient,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """POST /htmx/intervention/bulk-reject returns refreshed list."""
        pm_ids = await _seed_pending_matches(_db_factory, count=2)

        resp = await client.post(
            "/htmx/intervention/bulk-reject",
            data={"ids": ",".join(str(i) for i in pm_ids)},
        )

        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        html = resp.text
        assert 'data-testid="intervention-page"' in html
        assert "No pending matches" in html
        trigger = json.loads(resp.headers["HX-Trigger"])
        assert trigger == {
            "toast": {
                "message": "Rejected 2 matches for their issues only.",
                "level": "success",
            }
        }


class TestNavBadge:
    """Tests for the Intervention nav badge in the sidebar."""

    @pytest.mark.asyncio
    async def test_nav_badge_container_in_page(
        self,
        client: AsyncClient,
    ) -> None:
        """Authenticated page sidebar includes HTMX-polled intervention badge."""
        resp = await client.get("/intervention")

        assert resp.status_code == 200
        html = resp.text
        assert 'hx-get="/htmx/intervention/count"' in html

    @pytest.mark.asyncio
    async def test_nav_badge_shows_count_when_pending(
        self,
        client: AsyncClient,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Badge endpoint returns amber badge HTML when pending matches exist."""
        await _seed_pending_matches(_db_factory, count=3)

        resp = await client.get("/htmx/intervention/count")

        assert resp.status_code == 200
        html = resp.text
        assert "3" in html
        assert "count-badge-warning" in html

    @pytest.mark.asyncio
    async def test_nav_badge_empty_when_no_pending(
        self,
        client: AsyncClient,
    ) -> None:
        """Badge endpoint returns a layout-stable invisible fragment when no pending matches."""
        resp = await client.get("/htmx/intervention/count")

        assert resp.status_code == 200
        assert "opacity-0" in resp.text
        assert 'data-sidebar-count="0"' in resp.text
        assert "no-store" in resp.headers["cache-control"]


class TestDashboardPendingCount:
    """Direct handler tests for pending_match_count on the dashboard."""

    @pytest.mark.asyncio
    async def test_dashboard_shows_pending_count(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Dashboard includes pending match count when matches exist."""
        from pullbox.ui.routes import dashboard

        await _seed_pending_matches(_db_factory, count=3)

        req = _mock_request()
        req.url.path = "/"

        async with _db_factory() as session:
            resp = await dashboard(
                request=req,
                user=MagicMock(id=1),
                session=session,
            )

        assert resp.status_code == 200
        body = resp.body.decode()
        assert "3" in body
        assert "/intervention" in body

    @pytest.mark.asyncio
    async def test_dashboard_hides_banner_when_zero(
        self,
        _db_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Dashboard hides intervention banner when no pending matches."""
        from pullbox.ui.routes import dashboard

        req = _mock_request()
        req.url.path = "/"

        async with _db_factory() as session:
            resp = await dashboard(
                request=req,
                user=MagicMock(id=1),
                session=session,
            )

        assert resp.status_code == 200
        body = resp.body.decode()
        assert "pending match" not in body
