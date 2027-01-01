"""Exercise scoped search and real handoff reservations against offline clients."""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select

from pullbox.core.api_keys import ApiScope
from pullbox.models.blocklist import BlocklistEntry, BlocklistReason
from pullbox.models.download import DownloadHistory
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.models.search_log import SearchLog
from pullbox.services.auth_service import AuthService
from pullbox.services.download_service import DownloadService
from tests.api.test_intervention_api import _seed_pending_matches
from tests.api.test_issue_search_results import _create_issue, _make_release

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
pytest_plugins = ["conftest_security"]


@pytest.fixture
def sec_db(identity_probe_db):
    return identity_probe_db[1]


@pytest.fixture
async def call(sec_db, sec_user, unauthenticated_client):
    keys = {}
    async with sec_db.begin() as db:
        for name in ("read", "operator", "other"):
            scopes = [ApiScope.READ]
            if name != "read":
                scopes.append(ApiScope.ACQUISITION)
            raw, _ = await AuthService.generate_api_key(db, sec_user.id, name, scopes=scopes)
            keys[name] = {"X-API-Key": raw}

    async def request(path, body=None, *, key="operator", status=200):
        response = await unauthenticated_client.request(
            "GET" if body is None else "POST", "/api/v2" + path, headers=keys[key], json=body
        )
        assert response.status_code == status, (path, response.text[:200])
        for secret in (
            "example.com",
            "download_url",
            "submission_hold",
            "client-secret",
            "private-path",
            "fingerprint",
            "airdcpp://",
            "opaque-result",
            "getcomics.org",
        ):
            assert secret not in response.text
        return response.json()

    return request


@pytest.fixture
def offline(monkeypatch):
    client = SimpleNamespace(client_type="sabnzbd", add_nzb=AsyncMock(return_value="client-secret"))
    registry = MagicMock()
    registry.get_nzb_client.return_value = client
    sender = DownloadService(registry, AsyncMock())
    monkeypatch.setattr(
        "pullbox.composition.services.build_domain_download_service",
        AsyncMock(return_value=(sender, {})),
    )
    monkeypatch.setattr(
        "pullbox.composition.providers.build_registry", AsyncMock(return_value=(AsyncMock(), {}))
    )
    lookup = AsyncMock(
        return_value=[
            _make_release("Batman 001 (2016).cbz"),
            _make_release("Superman 005 (2020).cbr"),
        ]
    )
    monkeypatch.setattr("pullbox.services.search_service.SearchService.search_for_issue", lookup)
    return SimpleNamespace(lookup=lookup, send=client.add_nzb, registry=registry, sender=sender)


async def test_search_then_exact_approval_only(call, offline, sec_db):
    issue = await _create_issue(sec_db)
    path = f"/issues/{issue}"
    await call(path + "/search", {}, key="read", status=403)
    offline.lookup.assert_not_called()
    results = await call(path + "/search", {})
    assert len(results["matched"]) == len(results["rejected"]) == 1
    assert not results["rejected"][0].get("confirmation")
    assert results["issue_number_text"] == "1"
    body = {"confirmation": results["matched"][0]["confirmation"], "confirm_acquisition": True}
    for invalid in (
        {"confirm_acquisition": False},
        {"confirm_acquisition": 1},
        {"replace_existing_file": True},
        {"download_url": "forged"},
    ):
        await call(path + "/acquire", body | invalid, status=422)
    await call(path + "/acquire", body, key="read", status=403)
    await call(path + "/acquire", body, key="other", status=409)
    await call(f"/issues/{issue + 1}/acquire", body, status=409)
    offline.send.assert_not_called()
    result = await call(path + "/acquire", body, status=201)
    assert result["state"] == "sent"
    await call(path + "/acquire", body, status=409)
    offline.send.assert_awaited_once()
    assert "example.com" in offline.send.await_args.args[0]
    queue = await call("/downloads/queue", key="read")
    assert queue["items"][0]["id"] == result["download_id"]
    history = await call("/search/history", key="read")
    assert history["items"][0]["results_grabbed"] == 1
    assert history["items"][0]["id"] == results["search_log_id"]


@pytest.mark.parametrize("change", ["owned", "title", "manual_skip", "blocklist", "expired"])
async def test_recheck_before_handoff(call, sec_db, offline, change, monkeypatch):
    issue = await _create_issue(sec_db)
    path = f"/issues/{issue}"
    result = (await call(path + "/search", {}))["matched"][0]
    async with sec_db.begin() as db:
        row = await db.get(Issue, issue)
        if change == "owned":
            row.status = IssueStatus.OWNED
        elif change == "title":
            row.title = "Revised target"
        elif change == "manual_skip":
            row.manual_skip = True
        elif change == "blocklist":
            from pullbox.services.blocklist_service import BlocklistService

            await BlocklistService.add_entry(db, result["title"], BlocklistReason.MANUAL)
        else:
            monkeypatch.setattr("pullbox.services.api_acquisition.monotonic", lambda: float("inf"))
    await call(
        path + "/acquire",
        {"confirmation": result["confirmation"], "confirm_acquisition": True},
        status=409,
    )
    offline.send.assert_not_called()


@pytest.mark.parametrize("via_review", [False, True])
async def test_unconfirmed_is_visible_never_resent(call, offline, sec_db, via_review):
    offline.send.side_effect = TimeoutError("client-secret")
    if via_review:
        (pending,) = await _seed_pending_matches(sec_db, count=1)
        path = f"/intervention/{pending}"
        review = await call(path + "/preview", {"action": "approve"})
        path += "/confirm"
    else:
        issue = await _create_issue(sec_db)
        review = (await call(f"/issues/{issue}/search", {}))["matched"][0]
        path = f"/issues/{issue}/acquire"
    body = {"confirmation": review["confirmation"], "confirm_acquisition": True}
    answer = await call(path, body, status=202)
    assert answer["state"] == "unconfirmed"
    await call(path, body, status=409)
    download = await call(f"/downloads/{answer['download_id']}", key="read")
    assert download["recovery"] and download["state"] == "queued"
    if via_review:
        assert not (await call(f"/intervention/{pending}"))["actions"]
        await call(f"/intervention/{pending}/preview", {"action": "approve"}, status=409)
    offline.send.assert_awaited_once()


@pytest.mark.parametrize("action", ["approve", "reject", "blocklist"])
async def test_intervention_requires_exact_decision(call, sec_db, offline, action):
    (pending,) = await _seed_pending_matches(sec_db, count=1)
    path = f"/intervention/{pending}"
    listed = await call("/intervention", key="read")
    assert listed["items"][0]["id"] == pending
    await call(path + "/preview", {"action": action}, key="read", status=403)
    review = await call(path + "/preview", {"action": action})
    flag = "confirm_acquisition" if action == "approve" else "confirm_" + action
    body = {"confirmation": review["confirmation"], flag: True}
    other = "confirm_reject" if flag != "confirm_reject" else "confirm_blocklist"
    await call(path + "/confirm", {"confirmation": body["confirmation"], other: True}, status=409)
    await call(path + "/confirm", body | {other: True}, status=422)
    await call(path + "/confirm", body, key="other", status=409)
    offline.send.assert_not_called()
    await call(path + "/confirm", body)
    await call(path + "/confirm", body, status=409)
    assert offline.send.await_count == int(action == "approve")
    assert (await call("/intervention"))["total"] == 0
    async with sec_db() as db:
        row = await db.get(PendingMatch, pending)
        assert row.status == (
            PendingMatchStatus.APPROVED if action == "approve" else PendingMatchStatus.REJECTED
        )
        assert bool(await db.scalar(select(BlocklistEntry))) == (action == "blocklist")


async def test_recovery_read_only_and_changed_match_stale(call, sec_db, offline):
    pending, recovery = await _seed_pending_matches(sec_db, count=2)
    path = f"/intervention/{pending}"
    review = await call(path + "/preview", {"action": "approve"})
    async with sec_db.begin() as db:
        (await db.get(PendingMatch, pending)).download_url = "https://example.com/changed"
        (await db.get(PendingMatch, recovery)).match_details = {
            "source_kind": "client_file",
            "download_id": 33,
        }
    await call(
        path + "/confirm",
        {"confirmation": review["confirmation"], "confirm_acquisition": True},
        status=409,
    )
    assert not (await call(f"/intervention/{recovery}"))["actions"]
    for action in ("approve", "reject", "blocklist"):
        await call(f"/intervention/{recovery}/preview", {"action": action}, status=409)
    offline.send.assert_not_called()
    async with sec_db() as db:
        assert await db.scalar(select(DownloadHistory)) is None
        assert await db.scalar(select(SearchLog)) is None


async def test_torrent_requires_explicit_approval(call, sec_db, offline, monkeypatch):
    issue = await _create_issue(sec_db)
    offline.registry.get_torrent_client.return_value = SimpleNamespace(client_type="qbittorrent")
    offline.lookup.return_value = [_make_release("Batman 001 (2016).cbz", is_torrent=True)]

    async def submit(client, **kwargs):
        await kwargs["before_send"]()
        return "client-secret"

    torrent = AsyncMock(side_effect=submit)
    monkeypatch.setattr(offline.sender, "add_torrent_to_client", torrent)
    path = f"/issues/{issue}"
    match = (await call(path + "/search", {}))["matched"][0]
    assert match["protocol"] == "torrent"
    torrent.assert_not_awaited()
    await call(
        path + "/acquire",
        {"confirm_acquisition": True, "confirmation": match["confirmation"]},
        status=201,
    )
    torrent.assert_awaited_once()
    offline.send.assert_not_awaited()
    assert (await call("/downloads/queue"))["items"][0]["protocol"] == "torrent"


async def test_refused_and_historical_read_contracts(call, sec_db, offline):
    from pullbox.providers.base import DownloadClientError

    issue = await _create_issue(sec_db)
    offline.send.side_effect = DownloadClientError("client-secret", submission="refused")
    path = f"/issues/{issue}"
    item = (await call(path + "/search", {}))["matched"][0]
    await call(
        path + "/acquire",
        {"confirm_acquisition": True, "confirmation": item["confirmation"]},
        status=502,
    )
    async with sec_db.begin() as db:
        (await db.get(Issue, issue)).issue_number_text = "1A"
        row = await db.scalar(select(DownloadHistory))
        row.error_message = "client-secret"
        row.final_path = "/private-path"
        row.recovery_history = [
            {"action": "cleared", "reason": "user_cleared", "at": "2026-12-01T12:00:00+00:00"}
        ]
    assert (await call("/downloads/queue"))["total"] == 0
    history = (await call("/downloads/history?limit=1", key="read"))["items"][0]
    assert history["issue_number_text"] == "1A"
    assert history["recovery_history"][0]["label"] == "Hold cleared"
    assert (await call("/search/history"))["items"][0]["issue_number_text"] == "1"
    await call("/downloads/history?limit=201", status=422)


async def test_direct_discovery_is_bound_to_exact_attempt(call, sec_db, offline, monkeypatch):
    from pullbox.models.direct_acquisition import (
        DirectAcquisitionAttempt,
        DirectAcquisitionState,
        DirectProviderConfig,
    )
    from pullbox.providers.direct.contract import DirectCandidate, DirectParsedCandidate
    from pullbox.services.direct_search_coordinator import (
        DirectSearchOutcome,
        DirectSearchProvider,
        DirectValidatedCandidate,
    )
    from pullbox.services.release_validator import ReleaseValidator

    issue = await _create_issue(sec_db)
    async with sec_db.begin() as db:
        config = DirectProviderConfig(
            provider_id="pullbox.getcomics",
            display_name="GetComics",
            endpoint="http://offline.invalid",
            enabled=True,
        )
        db.add(config)
        await db.flush()
        provider = DirectSearchProvider(
            config.id, config.provider_id, config.display_name, config.endpoint, "client-secret"
        )
    title = "Batman 001 (2016).cbz"
    release = _make_release(title)
    candidate = DirectCandidate(
        provider_candidate_id="getcomics:batman-1",
        source_reference="https://getcomics.org/batman-1",
        display_title=title,
        raw_title=title,
        parsed=DirectParsedCandidate(series_title="Batman", issue_numbers=["1"], year=2016),
        provider_confidence=0.98,
    )
    validation = ReleaseValidator().validate_all_results(
        [release], wanted_series="Batman", wanted_issue=1, wanted_year=2016
    )[0][0]
    direct = DirectSearchOutcome(
        (DirectValidatedCandidate(provider, candidate, release, validation),), (), (), 1, 5
    )
    monkeypatch.setattr(
        "pullbox.composition.providers.build_registry", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        "pullbox.services.direct_search_coordinator.load_direct_search_providers",
        AsyncMock(return_value=(provider,)),
    )
    monkeypatch.setattr(
        "pullbox.services.search_service.SearchService._search_direct_safely",
        AsyncMock(return_value=direct),
    )
    runner = AsyncMock()

    async def plan(db, *, acquisition_id):
        row = await db.get(DirectAcquisitionAttempt, acquisition_id)
        row.state = DirectAcquisitionState.PLANNED
        return SimpleNamespace(
            attempt=row, selected_artifact=SimpleNamespace(id=37), initial_source=None
        )

    planner = AsyncMock(side_effect=plan)
    monkeypatch.setattr("pullbox.api.v2.acquisition.plan_direct_acquisition", planner)
    monkeypatch.setattr("pullbox.api.v2.acquisition.get_direct_acquisition_runner", lambda: runner)
    path = f"/issues/{issue}"
    match = (await call(path + "/search", {}))["matched"][0]
    assert match["protocol"] == "direct"
    planner.assert_not_awaited()
    async with sec_db.begin() as db:
        row = await db.scalar(select(DirectAcquisitionAttempt))
        row.provider_candidate_id = "changed"
    await call(
        path + "/acquire",
        {"confirmation": match["confirmation"], "confirm_acquisition": True},
        status=409,
    )
    planner.assert_not_awaited()
    match = (await call(path + "/search", {}))["matched"][0]
    answer = await call(
        path + "/acquire",
        {"confirmation": match["confirmation"], "confirm_acquisition": True},
        status=201,
    )
    attempt = answer["direct_attempt_id"]
    runner.dispatch.assert_awaited_once_with(attempt, 37, initial_source=None)
    assert (await call(f"/downloads/direct/{attempt}"))["issue_id"] == issue
    offline.send.assert_not_awaited()


async def test_airdcpp_is_explicit_and_uses_native_queue(
    call, sec_db, sec_app, offline, monkeypatch
):
    from pullbox.api.deps import get_settings_dep
    from pullbox.models.airdcpp import AirDcppClientSettings
    from pullbox.providers.airdcpp.supervisor import AirDcppSupervisorState
    from pullbox.services.airdcpp_search_types import DcSearchOutcome
    from tests.unit.test_airdcpp_acquisition import _candidate, _FakeApi, _seed

    client, issue = await _seed(sec_db)
    async with sec_db.begin() as db:
        db.add(
            AirDcppClientSettings(client_config_id=client, search_enabled=True, queue_priority=3)
        )
    coordinator = AsyncMock()
    coordinator.search.return_value = DcSearchOutcome(
        (_candidate(client),), (), (), 1, 1, 0, 1, False
    )
    monkeypatch.setattr(
        "pullbox.composition.airdcpp.get_airdcpp_search_coordinator", lambda: coordinator
    )
    monkeypatch.setattr(
        "pullbox.composition.airdcpp.load_airdcpp_search_clients",
        AsyncMock(return_value=(object(),)),
    )
    sec_app.dependency_overrides[get_settings_dep] = lambda: SimpleNamespace(airdcpp_enabled=True)
    async with sec_db() as observer:
        api = _FakeApi(observer)
        supervisor = SimpleNamespace(state=AirDcppSupervisorState.READY, api_client=api)
        monkeypatch.setattr(
            "pullbox.composition.airdcpp.get_airdcpp_supervisor_registry",
            lambda: {client: supervisor},
        )
        path = f"/issues/{issue}"
        await call(path + "/search", {})
        coordinator.search.assert_not_awaited()
        results = await call(path + "/search", {"include_dc": True})
        candidate = next(r for r in results["matched"] if r["protocol"] == "dc")
        assert api.mutations == 0 and results["dc"] == "complete"
        body = {"confirmation": candidate["confirmation"], "confirm_acquisition": True}
        answer = await call(path + "/acquire", body, status=201)
        await call(path + "/acquire", body, status=409)
        assert (await call(f"/downloads/{answer['download_id']}"))["protocol"] == "dc"
        assert api.mutations == 1
        offline.send.assert_not_awaited()


def test_acquisition_contract_does_not_rename_existing_schemas():
    from pullbox.app import create_app

    api = create_app().openapi()
    assert "Selection" in api["components"]["schemas"]
    assert "Decision" in api["components"]["schemas"]
    assert not any(
        k.endswith(("/retry", "/cancel", "/replace"))
        for k in api["paths"]
        if k.startswith("/api/v2/downloads/")
    )


async def test_search_with_existing_copy_or_pending_transfer_never_offers_acquisition(
    call, offline, sec_db
):
    issue = await _create_issue(sec_db)
    path = f"/issues/{issue}"
    for status in (IssueStatus.OWNED, IssueStatus.DOWNLOADING):
        async with sec_db.begin() as db:
            (await db.get(Issue, issue)).status = status
        results = await call(path + "/search", {})
        assert results["acquisition_blocked"]
        assert results["matched"][0]["confirmation"] is None
    offline.send.assert_not_called()


async def test_independent_approvals_cannot_reopen_a_held_submission(call, offline, sec_db):
    issue = await _create_issue(sec_db)
    path = f"/issues/{issue}"
    first = await call(path + "/search", {})
    second = await call(path + "/search", {}, key="other")
    offline.send.side_effect = TimeoutError("client-secret")
    for response, key, expected in ((first, "operator", 202), (second, "other", 409)):
        await call(
            path + "/acquire",
            {"confirmation": response["matched"][0]["confirmation"], "confirm_acquisition": True},
            key=key,
            status=expected,
        )
    assert (await call(path + "/search", {}))["matched"][0]["confirmation"] is None
    offline.send.assert_awaited_once()


async def test_owned_intervention_cannot_acquire(call, offline, sec_db):
    (pending,) = await _seed_pending_matches(sec_db, count=1)
    path = f"/intervention/{pending}"
    review = await call(path + "/preview", {"action": "approve"})
    async with sec_db.begin() as db:
        (await db.scalar(select(Issue))).status = IssueStatus.OWNED
    await call(
        path + "/confirm",
        {"confirmation": review["confirmation"], "confirm_acquisition": True},
        status=409,
    )
    await call(path + "/preview", {"action": "approve"}, status=409)
    offline.send.assert_not_called()
    async with sec_db() as db:
        assert (await db.get(PendingMatch, pending)).status == PendingMatchStatus.PENDING
