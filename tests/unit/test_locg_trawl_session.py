"""LOCG through TRAWL's session API and Pullbox's forwarder, with all network faked."""

import asyncio
import json
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from pydantic import SecretStr

from pullbox.core import metadata_proxy
from pullbox.core.metadata_proxy import ProxySettings, TrawlRoute
from pullbox.providers.metadata import locg_trawl
from pullbox.providers.metadata.locg import LocgProxyError
from pullbox.providers.metadata.locg_reader import LocgPreviewReader

ROUTE = TrawlRoute(enabled=True, host="trawl", mode="proxy", api_port=8191, forwarder_port=8193)
ISP = ProxySettings(
    enabled=True,
    host="isp.test",
    port=12323,
    locg=True,
    username=SecretStr("fixture-user"),
    password=SecretStr("fixture-pass"),
)
JSON_BODY = {"series_count": 1, "list": "<ul></ul>"}


class FakeForwarder:
    instances: ClassVar[list["FakeForwarder"]] = []

    def __init__(self, upstream, clients, port):
        self.upstream, self.clients, self.port = upstream, clients, port
        self.started = self.closed = False
        FakeForwarder.instances.append(self)

    async def start(self):
        self.started = True

    async def close(self):
        self.closed = True


@pytest.fixture
def trawl_api(monkeypatch):
    FakeForwarder.instances = []
    monkeypatch.setattr(locg_trawl, "LocgForwarder", FakeForwarder)
    monkeypatch.setattr(
        locg_trawl, "_resolve", AsyncMock(return_value=frozenset({"172.30.250.11"}))
    )
    monkeypatch.setattr(locg_trawl, "_local_address", lambda remote, port: "172.30.250.13")
    calls: list[tuple[str, str, dict]] = []
    replies: list[httpx.Response] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        calls.append((request.method, request.url.path, body))
        if request.method == "POST" and request.url.path == "/sessions":
            return httpx.Response(201, json={"id": body["id"]})
        if request.method == "DELETE":
            return httpx.Response(200, json={})
        return replies.pop(0)

    def factory(route, upstream):
        session = original(route, upstream)
        session._http = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://trawl:8191"
        )
        return session

    original = locg_trawl.TrawlApiSession
    monkeypatch.setattr(locg_trawl, "TrawlApiSession", factory)
    return calls, replies


def scraped(status=200, html=None):
    return httpx.Response(
        200, json={"statusCode": status, "html": json.dumps(JSON_BODY) if html is None else html}
    )


async def get(session, **kwargs):
    buf = bytearray()
    response = await session.get(
        "https://leagueofcomicgeeks.com/comic/get_comics",
        params=[("title", "saga"), ("format[]", "1")],
        headers={"X-Requested-With": "XMLHttpRequest"},
        content_callback=lambda chunk: buf.extend(chunk) or len(chunk),
        **kwargs,
    )
    return response, bytes(buf)


async def test_session_uses_forwarder_and_returns_raw_body(trawl_api):
    calls, replies = trawl_api
    replies += [scraped(), scraped()]
    session = locg_trawl.TrawlApiSession(ROUTE, ISP)
    response, body = await get(session)
    assert response.status_code == 200 and json.loads(body) == JSON_BODY
    await get(session)
    (forwarder,) = FakeForwarder.instances
    assert forwarder.started and forwarder.upstream is ISP
    assert forwarder.clients == frozenset({"172.30.250.11"}) and forwarder.port == 8193
    create, scrape, again = calls
    assert create[1] == "/sessions" and create[2]["proxy"] == "http://172.30.250.13:8193"
    assert "fixture" not in json.dumps(calls)
    assert scrape[1] == f"/sessions/{create[2]['id']}/scrape" == again[1]
    assert scrape[2]["url"].endswith("get_comics?title=saga&format%5B%5D=1")
    assert scrape[2]["headers"] == {"X-Requested-With": "XMLHttpRequest"}
    assert scrape[2]["maxTier"] == 3
    await session.close()
    assert calls[-1][0] == "DELETE" and forwarder.closed


async def test_expired_session_is_recreated_once(trawl_api):
    calls, replies = trawl_api
    replies += [httpx.Response(404, json={"error": "unknown session"}), scraped()]
    session = locg_trawl.TrawlApiSession(ROUTE, ISP)
    response, _ = await get(session)
    assert response.status_code == 200
    assert [c[1] for c in calls].count("/sessions") == 2
    assert len(FakeForwarder.instances) == 1


async def test_proxy_auth_failure_is_a_route_problem(trawl_api):
    _, replies = trawl_api
    replies.append(httpx.Response(500, json={"error": "proxy-authentication-failed"}))
    with pytest.raises(LocgProxyError, match="credentials"):
        await get(locg_trawl.TrawlApiSession(ROUTE, ISP))


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(500, json={"error": "All tiers exhausted. Last failure: cloudflare"}),
        httpx.Response(503, text="busy"),
        httpx.Response(200, json={"html": "{}"}),
    ],
)
async def test_trawl_faults_pause_like_an_outage(trawl_api, reply):
    _, replies = trawl_api
    replies.append(reply)
    response, body = await get(locg_trawl.TrawlApiSession(ROUTE, ISP))
    assert response.status_code == 503 and body == b""


async def test_unreachable_trawl_is_an_outage(monkeypatch):
    monkeypatch.setattr(locg_trawl, "_resolve", AsyncMock(side_effect=OSError("no dns")))
    with pytest.raises(ConnectionError):
        await get(locg_trawl.TrawlApiSession(ROUTE, ISP))


@pytest.fixture
def proxied(monkeypatch):
    monkeypatch.setattr(metadata_proxy, "_active", ProxySettings())
    monkeypatch.setattr(metadata_proxy, "_trawl", ROUTE)
    monkeypatch.setattr(metadata_proxy, "_trawl_proxy", ISP)


async def test_reader_uses_trawl_session_in_proxy_mode(proxied, monkeypatch):
    pytest.importorskip("selectolax.parser")
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())  # Skip the 30-second pacing.
    fake = Mock()
    client = AsyncMock()
    fake.return_value = client

    async def send(*args, content_callback, **kwargs):
        content_callback(
            json.dumps(
                {
                    "configurator": {
                        "list": "search",
                        "list_option": "series",
                        "extendable": 0,
                        "result_count": 1,
                    },
                    "list": '<ul id="comic-list-titles"><li><div class="title">'
                    '<a href="/comics/series/42/book">Book</a></div>'
                    '<div class="copy-really-small"><span>Press</span><span>2026 - Present</span>'
                    "</div></li></ul>",
                    "count": 1,
                    "series_count": 1,
                }
            ).encode()
        )
        return SimpleNamespace(status_code=200, headers={})

    client.get.side_effect = send
    monkeypatch.setattr(locg_trawl, "TrawlApiSession", fake)
    reader = LocgPreviewReader()
    page = await reader.series("Book")
    assert page.items[0].title == "Book"
    fake.assert_called_once_with(ROUTE, ISP)
    # Re-saving the upstream replaces the session, even with the same route.
    monkeypatch.setattr(metadata_proxy, "_trawl_proxy", ISP.model_copy(update={"port": 9999}))
    await reader.series("Book")
    assert fake.call_count == 2
    client.close.assert_awaited()


async def test_reader_artwork_uses_upstream_directly(proxied, monkeypatch):
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (170, 264)).save(buf, "JPEG")
    factory = Mock(
        side_effect=lambda **kw: httpx.MockTransport(
            lambda request: httpx.Response(
                200, stream=httpx.ByteStream(buf.getvalue()), headers={"content-type": "image/jpeg"}
            )
        )
    )
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", factory)
    assert await LocgPreviewReader().thumbnail(1436227)
    kwargs = factory.call_args.kwargs
    assert kwargs["proxy"].url.host == "isp.test" and kwargs["verify"] is True


@pytest.mark.parametrize(
    ("upstream", "message"),
    [
        (ProxySettings(), "Choose the proxy"),
        (ProxySettings(enabled=True, host="s.test", scheme="socks5", locg=True), "SOCKS5"),
    ],
)
async def test_unusable_upstream_never_connects(monkeypatch, upstream, message):
    monkeypatch.setattr(metadata_proxy, "_trawl", ROUTE)
    monkeypatch.setattr(metadata_proxy, "_trawl_proxy", upstream)
    fake = Mock()
    monkeypatch.setattr(locg_trawl, "TrawlApiSession", fake)
    with pytest.raises(LocgProxyError, match=message):
        await LocgPreviewReader().series("Book")
    fake.assert_not_called()


def test_metadata_source_follows_the_shared_proxy(monkeypatch):
    shared = ProxySettings(enabled=True, host="shared.test", metron=True)
    monkeypatch.setattr(metadata_proxy, "_active", shared)
    route = ROUTE.model_copy(update={"proxy_source": "metadata"})
    assert metadata_proxy.trawl_upstream(route) is shared
    assert metadata_proxy.trawl_upstream(ROUTE.model_copy(update={"mode": "direct"})) is None
