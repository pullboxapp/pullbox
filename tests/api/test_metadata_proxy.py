"""Settings and real provider clients, with every outbound transport intercepted."""

import io

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image
from pydantic import SecretStr
from sqlalchemy import select

from pullbox.api.deps import get_db_dep, require_interactive_auth
from pullbox.api.v1.config import router
from pullbox.api.v1.metadata_sources import router as metadata_router
from pullbox.models.config import SystemConfig
from pullbox.models.user import User
from pullbox.providers.metadata.comicvine import ComicVineProvider
from pullbox.providers.metadata.gcd_api_v2 import GcdApiV2Source, exchange_gcd_token
from pullbox.providers.metadata.gcd_thumbnail import fetch_thumbnail
from pullbox.providers.metadata.metron import MetronSource
from pullbox.services.diagnostic_sanitizer import redact_value
from pullbox.services.provider_artwork import ProviderArtworkClient

PATH = "/config/metadata-proxy"
SETTINGS = {
    "enabled": True,
    "scheme": "https",
    "host": "proxy.test",
    "port": 8080,
    "username": "fixture-user",
    "password": "fixture-p@ss:/#",
    "metron": True,
}
METRON_IMAGE = "https://static.metron.cloud/media/example.jpg"
CV_IMAGE = "https://comicvine.gamespot.com/a/uploads/example.jpg"


@pytest.fixture
async def client(db_session, monkeypatch):
    from pullbox.core import metadata_proxy

    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setattr(metadata_proxy, "_active", metadata_proxy.ProxySettings())
    monkeypatch.setattr(metadata_proxy, "_locg_enabled", None, raising=False)
    monkeypatch.setattr(metadata_proxy, "_failures", {})
    app = FastAPI()
    app.include_router(router)
    app.include_router(metadata_router, prefix="/api/v1")
    app.dependency_overrides[require_interactive_auth] = lambda: User(username="operator")
    app.dependency_overrides[get_db_dep] = lambda: db_session
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        yield api


@pytest.fixture
def calls(monkeypatch):
    sent = []
    init = httpx.AsyncHTTPTransport.__init__

    def record(self, *args, **kwargs):
        self.route = kwargs.get("proxy")
        init(self, *args, **kwargs)

    async def respond(self, request):
        sent.append((request, self.route))
        if self.route and self.route.url.host == "down.test":
            raise httpx.ProxyError("sensitive fake failure", request=request)
        if request.url.path.endswith(".jpg"):
            out = io.BytesIO()
            Image.new("RGB", (64, 80)).save(out, "JPEG")
            return httpx.Response(
                200,
                headers={"content-type": "image/jpeg", "content-length": str(out.tell())},
                stream=httpx.ByteStream(out.getvalue()),
            )
        return httpx.Response(200, json={"token": "fixture-gcd"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "__init__", record)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    return sent


async def test_disabled_default_test_before_save_and_secret_lifecycle(client, db_session, calls):
    initial = await client.get(PATH)
    assert initial.status_code == 200
    assert not any(initial.json()[k] for k in ("enabled", "comicvine", "metron", "gcd"))
    result = await client.post(PATH + "/test", json=SETTINGS)
    assert result.status_code == 200
    assert len(calls) == 1
    request, proxy = calls.pop()
    assert str(request.url) == "https://pullbox.app/"
    assert not {"authorization", "cookie", "proxy-authorization"}.intersection(request.headers)
    assert proxy.auth == (SETTINGS["username"], SETTINGS["password"])
    assert (await client.get(PATH)).json() == initial.json()
    saved = await client.put(PATH, json=SETTINGS)
    assert saved.status_code == 200
    assert saved.json()["credentials_saved"]
    row = (await db_session.scalars(select(SystemConfig))).one()
    assert row.value_type == "secret" and row.value.startswith("enc:")
    assert redact_value(row.key, row.value) == "[REDACTED]"
    for secret in (SETTINGS["username"], SETTINGS["password"]):
        assert secret not in row.value + saved.text + (await client.get(PATH)).text
    keep = dict(SETTINGS, username="", password="", gcd=True)
    assert (await client.put(PATH, json=keep)).json()["credentials_saved"]
    for field in ({"host": "other.test"}, {"scheme": "http"}, {"port": 9999}):
        assert (await client.post(PATH + "/test", json=keep | field)).status_code == 422
        assert (await client.put(PATH, json=keep | field)).status_code == 422
    assert not calls
    removed = await client.put(PATH, json=dict(keep, clear_credentials=True))
    assert not removed.json()["credentials_saved"]


@pytest.mark.parametrize(
    "invalid",
    [
        {"host": "https://evil.test/path"},
        {"host": "name@other.test"},
        {"port": 0},
        {"host": "host:port"},
        {"host": "169.254.169.254"},
        {"host": "a\nb"},
        {"url": "http://other.test"},
        {"scheme": "file"},
        {"username": ""},
        {"metron": False},
        {"password": "a" * 256, "scheme": "socks5"},
    ],
)
async def test_reject_bad_drafts_without_echo_or_network(client, calls, invalid):
    response = await client.post(PATH + "/test", json=SETTINGS | invalid)
    assert response.status_code == 422
    assert "fixture-" not in response.text
    assert not calls


@pytest.mark.parametrize("scheme", ["http", "https", "socks5"])
async def test_routing_covers_clients_created_before_save_and_gcd_signin(client, calls, scheme):
    cv = ComicVineProvider("fake")
    metron = MetronSource(SecretStr("fake"))
    gcd = GcdApiV2Source(SecretStr("fake"))
    async with cv._client, metron.client, gcd.client:
        await metron.client.get("series/")
        assert (await client.put(PATH, json=dict(SETTINGS, scheme=scheme))).status_code == 200
        await metron.client.get("series/")
        await gcd.client.get("series/")
        await cv._client.get("/issues/")
        assert [p.url.scheme if p else None for _, p in calls] == [None, scheme, None, None]
        assert (
            await client.put(PATH, json=dict(SETTINGS, scheme=scheme, comicvine=True, gcd=True))
        ).status_code == 200
        await cv._client.get("/issues/")
        await gcd.client.get("series/")
        await exchange_gcd_token(SecretStr("test"), SecretStr("test"))
        assert all(proxy and proxy.url.scheme == scheme for _, proxy in calls[-3:])
        assert (await client.put(PATH, json=dict(SETTINGS, enabled=False))).status_code == 200
        await metron.client.get("series/")
        assert calls[-1][1] is None


async def test_no_direct_retry_or_raw_proxy_errors(client, calls):
    down = dict(SETTINGS, host="down.test")
    result = await client.post(PATH + "/test", json=down)
    assert result.status_code == 502 and "proxy" in result.text.lower()
    assert "sensitive" not in result.text
    assert (await client.put(PATH, json=down)).status_code == 200
    async with MetronSource(SecretStr("test")).client as http:
        with pytest.raises(httpx.ProxyError):
            await http.get("series/")
    assert len(calls) == 2 and all(p for _, p in calls)
    status = await client.get(PATH)
    assert "sensitive" not in status.text
    assert "Metron" in status.json()["warning"]


async def test_public_art_and_signed_gcd_downloads_use_separate_clean_requests(
    client, calls, tmp_path
):
    assert (await client.put(PATH, json=dict(SETTINGS, gcd=True))).status_code == 200
    async with ProviderArtworkClient() as art:
        assert await art.download_cover(METRON_IMAGE, tmp_path / "metron.jpg")
        assert await art.download_cover(CV_IMAGE, tmp_path / "cv.jpg")
        assert not await art.download_cover("http://localhost/x", tmp_path / "bad.jpg")
    ticket = SecretStr("https://files1.comics.org/img/gcd/covers_by_id/1/w400/2.jpg?verify=x")
    assert await fetch_thumbnail(ticket)
    assert [bool(proxy) for _, proxy in calls] == [True, False, True]
    for req, _ in calls:
        assert "authorization" not in req.headers and "cookie" not in req.headers


async def test_browser_cover_is_scoped_to_issued_reference_and_active_route(client, calls):
    from pullbox.services.provider_artwork import browser_cover

    assert browser_cover(METRON_IMAGE) == METRON_IMAGE
    assert (await client.put(PATH, json=SETTINGS)).status_code == 200
    assert browser_cover(CV_IMAGE) == CV_IMAGE
    assert browser_cover("/api/v1/series/1/cover") == "/api/v1/series/1/cover"
    ticket = browser_cover(METRON_IMAGE)
    assert ticket.startswith("/api/v1/metadata/artwork/") and "metron" not in ticket
    assert (await client.get(ticket + "x")).status_code == 404
    assert not calls
    response = await client.get(ticket)
    assert response.status_code == 200 and response.headers["content-type"] == "image/jpeg"
    assert len(calls) == 1 and calls[0][1].url.host == "proxy.test"
    assert "authorization" not in calls[0][0].headers
    assert (await client.put(PATH, json=dict(SETTINGS, enabled=False))).status_code == 200
    assert (await client.get(ticket)).status_code == 404
    assert len(calls) == 1


async def test_restart_restores_route_and_unreadable_secret_blocks_traffic(
    client, calls, db_session
):
    from pullbox.core import metadata_proxy
    from pullbox.services.metadata_proxy import KEY, load_proxy

    assert (await client.put(PATH, json=SETTINGS)).status_code == 200
    metadata_proxy.activate(metadata_proxy.ProxySettings())
    await load_proxy(db_session)
    async with MetronSource(SecretStr("test")).client as http:
        await http.get("series/")
        assert calls[-1][1].auth == (SETTINGS["username"], SETTINGS["password"])
        row = await db_session.get(SystemConfig, KEY)
        row.value = "enc:damaged"
        await db_session.commit()
        await load_proxy(db_session)
        with pytest.raises(httpx.ProxyError):
            await http.get("series/")
        assert len(calls) == 1
        assert (await client.get(PATH)).json()["unreadable"]
        assert (await client.put(PATH, json={})).status_code == 422
        assert (await client.put(PATH, json={"clear_credentials": True})).status_code == 200


async def test_401_through_proxy_stays_stopped_after_proxy_change(client, monkeypatch):
    from pullbox.core.provider_cooldown import ProviderCooldown
    from pullbox.schemas.metadata_sources import SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceError

    attempts = []

    async def reject(self, request):
        attempts.append(request.url.host)
        return httpx.Response(401)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reject)
    assert (await client.put(PATH, json=SETTINGS)).status_code == 200
    metron = MetronSource(SecretStr("test"), cooldown=ProviderCooldown())
    async with metron.client:
        for host in ["proxy.test", "other.test"]:
            assert (await client.put(PATH, json=dict(SETTINGS, host=host))).status_code == 200
            with pytest.raises(MetadataSourceError) as error:
                await metron.check()
            assert error.value.status is SourceStatus.AUTHENTICATION_FAILED
    assert attempts == ["metron.cloud"]


async def test_existing_environment_routes_and_signed_gcd_isolation(client, calls, monkeypatch):
    monkeypatch.setenv("https_proxy", "http://existing.test:3128")
    monkeypatch.setenv("no_proxy", "www.comics.org")
    async with (
        MetronSource(SecretStr("test")).client as metron,
        GcdApiV2Source(SecretStr("test")).client as gcd,
    ):
        await metron.get("series/")
        await gcd.get("series/")
        assert calls[0][1] and calls[0][1].url.host == "existing.test"
        assert calls[1][1] is None
        ticket = SecretStr("https://files1.comics.org/img/gcd/covers_by_id/1/w400/2.jpg?verify=x")
        assert await fetch_thumbnail(ticket)
        assert calls[-1][1] is None
        assert (await client.put(PATH, json=SETTINGS)).status_code == 200
        await metron.get("series/")
        assert calls[-1][1].url.host == "proxy.test"


async def test_expired_and_unapproved_artwork_never_fetch(client, calls, monkeypatch):
    from pullbox.services import provider_artwork as art

    assert (await client.put(PATH, json=SETTINGS)).status_code == 200
    ticket = art.browser_cover(METRON_IMAGE)
    assert not art.browser_cover("https://metron.cloud/api/series/")
    assert not art.browser_cover("//metron.cloud/media/cover.jpg")
    assert not art.browser_cover("https://metron.cloud/media/cover.jpg?token=not-public")
    now = art.monotonic()
    monkeypatch.setattr(art, "monotonic", lambda: now + 901)
    assert (await client.get(ticket)).status_code == 404
    assert not calls


async def test_issue_cover_does_not_send_the_browser_to_proxied_provider(client):
    from types import SimpleNamespace

    from pullbox.services.detail_acquisition import DetailState
    from pullbox.ui.routes import templates

    assert (await client.put(PATH, json=SETTINGS)).status_code == 200
    html = templates.env.get_template("partials/issue_detail_hero.html").render(
        action=DetailState("wanted", False, False, False, False, False),
        detail=SimpleNamespace(provider=None, publication=()),
        issue=SimpleNamespace(
            id=1,
            cover_url=METRON_IMAGE,
            issue_number=1,
            page_count=None,
            series=SimpleNamespace(title="Example"),
            status=SimpleNamespace(value="wanted"),
        ),
    )
    assert METRON_IMAGE not in html
    assert "/api/v1/metadata/artwork/" in html
