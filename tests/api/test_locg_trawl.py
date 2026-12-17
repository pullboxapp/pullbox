"""Settings for routing LOCG through TRAWL, with no real network access."""

from unittest.mock import AsyncMock

import certifi
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from pullbox.api.deps import get_db_dep, require_interactive_auth
from pullbox.api.v1.config import router
from pullbox.core import metadata_proxy
from pullbox.models.config import SystemConfig
from pullbox.models.user import User
from pullbox.providers.metadata.locg import LocgDiscovery
from pullbox.providers.metadata.locg_reader import LocgPreviewReader
from pullbox.services import metadata_proxy as service

PATH = "/config/locg-trawl"


@pytest.fixture
async def app(db_session, monkeypatch):
    monkeypatch.setattr(metadata_proxy, "_active", metadata_proxy.ProxySettings())
    monkeypatch.setattr(metadata_proxy, "_trawl", metadata_proxy.TrawlRoute())
    monkeypatch.setattr(metadata_proxy, "_trawl_proxy", metadata_proxy.ProxySettings())
    monkeypatch.setattr(metadata_proxy, "_locg_enabled", None, raising=False)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_interactive_auth] = lambda: User(username="operator")
    app.dependency_overrides[get_db_dep] = lambda: db_session
    app.state.locg_discovery = LocgDiscovery(LocgPreviewReader())
    return app


@pytest.fixture
async def client(app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        yield api


async def stored(db_session):
    return (
        await db_session.execute(select(SystemConfig).where(SystemConfig.key == service.TRAWL_KEY))
    ).scalar_one_or_none()


async def test_defaults_off_and_save_switches_locg_route(client, db_session):
    state = (await client.get(PATH)).json()
    assert state["enabled"] is False and state["host"] == "trawl" and state["port"] == 8192
    assert state["ca_file"] == "/config/trawl-ca/ca.crt" and not state["unreadable"]
    shared = metadata_proxy.ProxySettings(enabled=True, host="proxy.test", locg=True)
    metadata_proxy.activate(shared)
    assert metadata_proxy.locg_proxy() is shared

    body = {"enabled": True, "host": "trawl", "port": 8192, "ca_file": certifi.where()}
    saved = (await client.put(PATH, json=body)).json()
    assert saved["enabled"] and saved["ca_readable"]
    route = metadata_proxy.locg_proxy()
    assert isinstance(route, metadata_proxy.TrawlRoute) and route.ca_file == certifi.where()
    row = await stored(db_session)
    assert row is not None and row.value_type == "json"

    # A restart restores the saved route.
    metadata_proxy.activate_trawl(metadata_proxy.TrawlRoute())
    await service.load_proxy(db_session)
    assert isinstance(metadata_proxy.locg_proxy(), metadata_proxy.TrawlRoute)
    metadata_proxy.activate(shared)  # No shared proxy row was saved in this test.

    await client.put(PATH, json=body | {"enabled": False})
    assert metadata_proxy.locg_proxy() is shared


async def test_enabling_requires_experimental_locg(client, app, db_session):
    app.state.locg_discovery = None
    response = await client.put(PATH, json={"enabled": True})
    assert response.status_code == 422 and "Experimental LOCG" in response.text
    assert await stored(db_session) is None


@pytest.mark.parametrize(
    "body",
    [
        {"enabled": True, "host": "http://trawl"},
        {"port": 70000},
        {"ca_file": "relative/ca.crt"},
        {"enabled": "yes"},
        {"secret": "x"},
        ["not", "an", "object"],
    ],
)
async def test_bad_drafts_are_rejected_and_not_saved(client, db_session, body):
    response = await client.put(PATH, json=body)
    assert response.status_code == 422
    assert await stored(db_session) is None


async def test_unreadable_saved_route_pauses_locg(db_session, monkeypatch):
    shared = metadata_proxy.ProxySettings(enabled=True, host="proxy.test", locg=True)
    monkeypatch.setattr(metadata_proxy, "_active", shared)
    monkeypatch.setattr(metadata_proxy, "_trawl", metadata_proxy.TrawlRoute())
    db_session.add(SystemConfig(key=service.TRAWL_KEY, value="{not json", value_type="json"))
    await db_session.commit()
    await service.load_proxy(db_session)
    assert metadata_proxy.locg_proxy() is None
    assert service.public_trawl(None)["unreadable"] is True


async def test_connection_test_reports_missing_ca_without_network(client, tmp_path, monkeypatch):
    sent: list[object] = []

    async def never(*args, **kwargs):  # pragma: no cover - must not run
        sent.append(args)
        raise AssertionError("network used")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", never)
    body = {"enabled": True, "ca_file": str(tmp_path / "missing.crt")}
    response = await client.post(PATH + "/test", json=body)
    assert response.status_code == 502 and "can't read" in response.text
    assert not sent and metadata_proxy.locg_proxy() is None


async def test_connection_test_goes_through_trawl_with_its_ca(client, monkeypatch):
    seen = []
    init = httpx.AsyncHTTPTransport.__init__

    def record(self, *args, **kwargs):
        self.route = kwargs.get("proxy")
        init(self, *args, **kwargs)

    async def respond(self, request):
        seen.append((str(request.url), self.route.url if self.route else None))
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "__init__", record)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    body = {"enabled": True, "host": "trawl", "port": 8192, "ca_file": certifi.where()}
    response = await client.post(PATH + "/test", json=body)
    assert response.status_code == 200 and "No LOCG request" in response.text
    assert seen == [("https://pullbox.app/", httpx.URL("http://trawl:8192"))]
    # Testing never saves or switches the route.
    assert metadata_proxy.locg_proxy() is None


PROXY_MODE = {
    "enabled": True,
    "host": "trawl",
    "mode": "proxy",
    "proxy_source": "dedicated",
    "api_port": 8191,
    "forwarder_port": 8193,
    "proxy": {
        "scheme": "http",
        "host": "isp.test",
        "port": 12323,
        "username": "fixture-user",
        "password": "fixture-p@ss:/#",
    },
}


async def test_proxy_mode_saves_an_encrypted_locg_proxy(client, db_session):
    response = await client.put(PATH, json=PROXY_MODE)
    assert response.status_code == 200, response.text
    state = response.json()
    assert state["mode"] == "proxy" and state["proxy"]["host"] == "isp.test"
    assert state["proxy"]["credentials_saved"] and "fixture" not in response.text
    row = (
        await db_session.execute(
            select(SystemConfig).where(SystemConfig.key == service.TRAWL_PROXY_KEY)
        )
    ).scalar_one()
    assert "fixture" not in row.value and row.value_type == "secret"
    route = metadata_proxy.locg_proxy()
    assert isinstance(route, metadata_proxy.TrawlRoute) and route.proxied
    upstream = metadata_proxy.trawl_upstream(route)
    assert upstream is not None and upstream.auth == ("fixture-user", "fixture-p@ss:/#")

    # Blank credentials keep the saved pair for the same endpoint.
    blank = PROXY_MODE | {"proxy": PROXY_MODE["proxy"] | {"username": "", "password": ""}}
    assert (await client.put(PATH, json=blank)).status_code == 200
    assert metadata_proxy.trawl_upstream(metadata_proxy.locg_proxy()).auth[0] == "fixture-user"
    moved = blank | {"proxy": blank["proxy"] | {"host": "other.test"}}
    response = await client.put(PATH, json=moved)
    assert response.status_code == 422 and "credentials" in response.text

    # Restart restores both rows.
    metadata_proxy.activate_trawl(metadata_proxy.TrawlRoute())
    metadata_proxy.activate_trawl_proxy(metadata_proxy.ProxySettings())
    await service.load_proxy(db_session)
    route = metadata_proxy.locg_proxy()
    assert metadata_proxy.trawl_upstream(route).auth[0] == "fixture-user"


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (PROXY_MODE | {"proxy": PROXY_MODE["proxy"] | {"scheme": "socks5"}}, "SOCKS5"),
        (PROXY_MODE | {"proxy": {"scheme": "http", "host": "", "port": 8080}}, "LOCG proxy host"),
        (PROXY_MODE | {"proxy": PROXY_MODE["proxy"] | {"host": ""}}, "Check the TRAWL host"),
        (PROXY_MODE | {"proxy_source": "metadata", "proxy": None}, "Metadata proxy first"),
        (PROXY_MODE | {"forwarder_port": 0}, "Check the TRAWL host"),
        (PROXY_MODE | {"mode": "tunnel"}, "Check the TRAWL host"),
    ],
)
async def test_proxy_mode_rejects_unusable_upstreams(client, db_session, body, message):
    body = {k: v for k, v in body.items() if v is not None}
    response = await client.put(PATH, json=body)
    assert response.status_code == 422 and message in response.text
    assert await stored(db_session) is None


async def test_metadata_source_uses_an_http_shared_proxy(client):
    metadata_proxy.activate(
        metadata_proxy.ProxySettings(enabled=True, host="shared.test", scheme="https", metron=True)
    )
    body = {k: v for k, v in PROXY_MODE.items() if k != "proxy"} | {"proxy_source": "metadata"}
    response = await client.put(PATH, json=body)
    assert response.status_code == 200 and response.json()["metadata_proxy_ready"]
    assert metadata_proxy.trawl_upstream(metadata_proxy.locg_proxy()).host == "shared.test"


async def test_proxy_mode_test_checks_trawl_and_proxy_without_locg(client, monkeypatch):
    seen = []
    init = httpx.AsyncHTTPTransport.__init__

    def record(self, *args, **kwargs):
        self.route = kwargs.get("proxy")
        init(self, *args, **kwargs)

    async def respond(self, request):
        seen.append((str(request.url), self.route.url.host if self.route else None))
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "__init__", record)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    response = await client.post(PATH + "/test", json=PROXY_MODE)
    assert response.status_code == 200 and "No LOCG request" in response.text
    assert seen == [("http://trawl:8191/health", None), ("https://pullbox.app/", "isp.test")]
    assert metadata_proxy.locg_proxy() is None


SHARED = {"enabled": True, "host": "proxy.test", "port": 3128, "metron": True, "locg": True}
DIRECT = {"enabled": True, "host": "trawl", "port": 8192, "ca_file": certifi.where()}


async def test_turning_off_trawl_closes_session_and_forwarder_on_save(
    client, app, db_session, monkeypatch
):
    assert (await client.put(PATH, json=PROXY_MODE)).status_code == 200
    reader = app.state.locg_discovery._reader
    transport = reader._session.client(metadata_proxy.locg_proxy())
    forwarder = transport._forwarder = AsyncMock()
    transport._session = "offline-test"
    delete_session = AsyncMock()
    monkeypatch.setattr(transport._http, "delete", delete_session)
    with monkeypatch.context() as failure:
        failure.setattr(db_session, "commit", AsyncMock(side_effect=RuntimeError("test failure")))
        with pytest.raises(RuntimeError, match="test failure"):
            await client.put(PATH, json={"enabled": False})
        await db_session.rollback()
    assert service.trawl_enabled()
    forwarder.close.assert_not_awaited()
    delete_session.assert_not_awaited()

    assert (await client.put(PATH, json={"enabled": False})).status_code == 200
    assert not service.trawl_enabled()
    forwarder.close.assert_awaited_once()
    delete_session.assert_awaited_once()
    assert transport._http.is_closed and reader._session._client is None


async def test_route_and_secret_commit_together_without_rewriting_shared_preferences(
    client, db_session, monkeypatch
):
    assert (await client.put("/config/metadata-proxy", json=SHARED)).status_code == 200
    original = metadata_proxy.locg_proxy()
    original_secret = (await db_session.get(SystemConfig, service.KEY)).value
    commit = AsyncMock(wraps=db_session.commit)
    monkeypatch.setattr(db_session, "commit", commit)
    with monkeypatch.context() as failure:
        encrypt = service.encrypt_secret

        def fail_dedicated(value):
            if "isp.test" in value:
                raise RuntimeError("simulated secret write failure")
            return encrypt(value)

        failure.setattr(service, "encrypt_secret", fail_dedicated)
        with pytest.raises(RuntimeError, match="simulated secret write failure"):
            await client.put(PATH, json=PROXY_MODE)
        await db_session.rollback()
    commit.assert_not_awaited()
    assert metadata_proxy.locg_proxy() is original
    assert (await client.get("/config/metadata-proxy")).json()["locg"]
    assert await stored(db_session) is None
    assert await db_session.get(SystemConfig, service.TRAWL_PROXY_KEY) is None

    assert (await client.put(PATH, json=PROXY_MODE)).status_code == 200
    commit.assert_awaited_once()
    assert service.trawl_enabled()
    assert (await client.get("/config/metadata-proxy")).json()["locg"]
    assert (await db_session.get(SystemConfig, service.KEY)).value == original_secret
    assert (await client.get(PATH)).json()["proxy"]["credentials_saved"]


async def test_enabling_trawl_preserves_the_shared_locg_switch(client):
    assert (await client.put("/config/metadata-proxy", json=SHARED)).status_code == 200
    response = await client.put(PATH, json=DIRECT)
    assert response.status_code == 200
    assert "metadata_proxy" not in response.json()
    saved = (await client.get("/config/metadata-proxy")).json()
    assert saved["locg"] and saved["enabled"] and saved["metron"]
    assert saved["locg_via_trawl"] is True
    assert metadata_proxy.requires_proxy("metron.cloud")
    # Saving again changes nothing more.
    assert "metadata_proxy" not in (await client.put(PATH, json=DIRECT)).json()


async def test_locg_only_shared_proxy_is_preserved(client):
    body = SHARED | {"metron": False}
    assert (await client.put("/config/metadata-proxy", json=body)).status_code == 200
    assert (await client.put(PATH, json=DIRECT)).status_code == 200
    shared = (await client.get("/config/metadata-proxy")).json()
    assert shared["enabled"] and shared["locg"]
    assert isinstance(metadata_proxy.locg_proxy(), metadata_proxy.TrawlRoute)


async def test_locg_only_shared_proxy_remains_available_as_configured_upstream(client, db_session):
    body = SHARED | {"metron": False}
    assert (await client.put("/config/metadata-proxy", json=body)).status_code == 200
    route = {k: v for k, v in PROXY_MODE.items() if k != "proxy"} | {"proxy_source": "metadata"}
    response = await client.put(PATH, json=route)
    assert response.status_code == 200
    assert await stored(db_session) is not None
    assert metadata_proxy.trawl_upstream(metadata_proxy.locg_proxy()).host == "proxy.test"
    assert (await client.get("/config/metadata-proxy")).json()["locg"] is True


@pytest.mark.parametrize("use_proxy", [True, False])
async def test_shared_preference_survives_resolver_edits_and_restart(client, db_session, use_proxy):
    assert (await client.put("/config/locg-access", json={"enabled": True})).is_success
    assert (await client.put(PATH, json=DIRECT)).is_success
    for selected in (not use_proxy, use_proxy):
        saved = await client.put("/config/metadata-proxy", json=SHARED | {"locg": selected})
        assert saved.status_code == 200
        assert saved.json()["locg"] is selected and saved.json()["locg_via_trawl"]
        assert isinstance(metadata_proxy.locg_route(), metadata_proxy.TrawlRoute)
    assert (await client.put(PATH, json=DIRECT)).is_success
    await service.load_proxy(db_session)
    assert (await client.get("/config/metadata-proxy")).json()["locg"] is use_proxy
    assert isinstance(metadata_proxy.locg_route(), metadata_proxy.TrawlRoute)
    assert (await client.put(PATH, json={"enabled": False})).is_success
    expected = "proxy" if use_proxy else "direct"
    assert (await client.get("/config/locg-access")).json() == {"enabled": True, "route": expected}
    assert metadata_proxy.requires_proxy("metron.cloud")
