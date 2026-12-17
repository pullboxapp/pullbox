"""Access is independent from network configuration. No live provider requests."""

from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from pullbox.api.deps import get_db_dep, require_interactive_auth
from pullbox.api.v1.config import router
from pullbox.core import metadata_proxy as routes
from pullbox.models.config import SystemConfig
from pullbox.models.user import User
from pullbox.providers.metadata.locg import LocgDiscovery
from pullbox.services import metadata_proxy as service

ACCESS = "/config/locg-access"
SHARED = "/config/metadata-proxy"
TRAWL = "/config/locg-trawl"


@pytest.fixture
async def app(db_session, monkeypatch):
    monkeypatch.setattr(routes, "_active", routes.ProxySettings())
    monkeypatch.setattr(routes, "_trawl", routes.TrawlRoute())
    monkeypatch.setattr(routes, "_trawl_proxy", routes.ProxySettings())
    monkeypatch.setattr(routes, "_locg_enabled", None, raising=False)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_interactive_auth] = lambda: User(username="operator")
    app.dependency_overrides[get_db_dep] = lambda: db_session
    app.state.locg_discovery = LocgDiscovery(AsyncMock())
    return app


@pytest.fixture
async def client(app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


async def test_only_explicit_opt_in_allows_direct_and_settings_survive_restart(client, db_session):
    assert (await client.get(ACCESS)).json() == {"enabled": False, "route": "direct"}
    assert routes.locg_route() is None
    assert (await client.put(ACCESS, json={"enabled": True})).json() == {
        "enabled": True,
        "route": "direct",
    }
    await service.load_proxy(db_session)
    assert isinstance(routes.locg_route(), routes.DirectLocg)
    assert (
        await client.put(SHARED, json={"host": "proxy.test", "enabled": True, "locg": True})
    ).is_success
    assert routes.locg_route() is routes._active
    assert (await client.put(ACCESS, json={"enabled": False})).is_success
    await service.load_proxy(db_session)
    assert routes.locg_route() is None and routes._active.locg
    assert (await client.put(ACCESS, json={"enabled": True})).json()["route"] == "proxy"
    assert routes.locg_route() is routes._active
    assert (await client.put(SHARED, json={"enabled": False})).is_success
    assert isinstance(routes.locg_route(), routes.DirectLocg)


@pytest.mark.parametrize(
    ("path", "settings"),
    [
        (SHARED, {"host": "proxy.test", "enabled": True, "locg": True}),
        (TRAWL, {"enabled": True, "host": "trawl.test"}),
    ],
)
async def test_configuring_a_route_does_not_enable_a_new_provider(
    client, db_session, path, settings
):
    assert (await client.put(path, json=settings)).is_success
    assert routes.locg_route() is None
    await service.load_proxy(db_session)
    assert routes.locg_route() is None
    assert (await client.put(ACCESS, json={"enabled": True})).is_success
    assert routes.locg_route().host == settings["host"]


async def test_existing_resolver_preserved_and_disable_closes_reader_without_removing_route(
    client, db_session, app
):
    db_session.add(SystemConfig(key=service.TRAWL_KEY, value='{"enabled":true}', value_type="json"))
    await db_session.commit()
    await service.load_proxy(db_session)
    assert (await client.get(ACCESS)).json() == {"enabled": True, "route": "trawl"}
    assert (await client.put(ACCESS, json={"enabled": False})).is_success
    app.state.locg_discovery._reader.aclose.assert_awaited_once()
    assert routes.locg_route() is None and routes._trawl.enabled
    await service.load_proxy(db_session)
    assert routes.locg_route() is None
    assert (await client.put(ACCESS, json={"enabled": True})).is_success
    assert routes.locg_route() is routes._trawl


async def test_disable_and_feature_gate_and_strict_input(client, app):
    for payload in ({}, {"enabled": "false"}, {"enabled": 1}, {"enabled": True, "proxy": True}):
        assert (await client.put(ACCESS, json=payload)).status_code == 422
    assert (await client.post(ACCESS + "/test")).status_code == 409
    app.state.locg_discovery = None
    assert (await client.put(ACCESS, json={"enabled": True})).status_code == 404
    assert (await client.post(ACCESS + "/test")).status_code == 404
    assert routes.locg_route() is None


async def test_failed_commit_does_not_change_access(client, db_session, monkeypatch):
    monkeypatch.setattr(db_session, "commit", AsyncMock(side_effect=RuntimeError("failed")))
    with pytest.raises(RuntimeError, match="failed"):
        await client.put(ACCESS, json={"enabled": True})
    assert routes.locg_route() is None


async def test_access_changes_wake_queues_after_commit(client, app):
    covers = app.state.cover_queue = Mock()
    sync = app.state.series_sync = Mock()
    observed = []
    covers.wake.side_effect = lambda: observed.append(routes.locg_enabled())
    for enabled in (True, False, True):
        assert (await client.put(ACCESS, json={"enabled": enabled})).is_success
    assert observed == [True, False, True]
    assert sync.changed.set.call_count == 3


async def test_route_test_uses_saved_path_never_calls_locg(client, monkeypatch):
    sent = []
    init = httpx.AsyncHTTPTransport.__init__

    def record(self, *args, **kwargs):
        self.route = kwargs.get("proxy")
        init(self, *args, **kwargs)

    async def respond(self, request):
        sent.append((request.method, request.url.host, self.route.url.host if self.route else None))
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "__init__", record)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    assert (await client.put(ACCESS, json={"enabled": True})).is_success
    assert (await client.post(ACCESS + "/test")).is_success
    assert (
        await client.put(SHARED, json={"host": "proxy.test", "enabled": True, "locg": True})
    ).is_success
    assert (await client.post(ACCESS + "/test")).is_success
    routes.activate(None)
    assert (await client.post(ACCESS + "/test")).status_code == 409
    assert sent == [("HEAD", "pullbox.app", None), ("HEAD", "pullbox.app", "proxy.test")]
