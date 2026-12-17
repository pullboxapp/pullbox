"""LOCG through TRAWL's forward proxy: precedence, CA trust and fail-closed behavior."""

import io
import json
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import certifi
import httpx
import pytest
from PIL import Image
from pydantic import ValidationError

from pullbox.core import metadata_proxy
from pullbox.core.metadata_proxy import ProxySettings, TrawlRoute
from pullbox.providers.metadata.locg import LocgProxyError
from pullbox.providers.metadata.locg_reader import LocgPreviewReader

SHARED = ProxySettings(enabled=True, host="proxy.test", port=1080, scheme="socks5", locg=True)


@pytest.fixture
def trawl(monkeypatch):
    route = TrawlRoute(enabled=True, host="trawl", port=8192, ca_file=certifi.where())
    monkeypatch.setattr(metadata_proxy, "_active", SHARED)
    monkeypatch.setattr(metadata_proxy, "_trawl", route)
    return route


@pytest.fixture
def curl(monkeypatch):
    requests = pytest.importorskip("curl_cffi.requests")
    pytest.importorskip("selectolax.parser")
    factory = Mock()
    client = AsyncMock()
    factory.return_value = client
    monkeypatch.setattr(requests, "AsyncSession", factory)
    body = {
        "configurator": {
            "list": "search",
            "list_option": "series",
            "extendable": 0,
            "result_count": 1,
        },
        "list": """<ul id="comic-list-titles"><li>
<div class="title"><a href="/comics/series/42/book">Book</a></div>
<div class="copy-really-small"><span>Press</span><span>2026 - Present</span></div>
</li></ul>""",
        "count": 1,
        "series_count": 1,
    }

    async def send(*args, content_callback, **kwargs):
        content_callback(json.dumps(body).encode())
        return SimpleNamespace(status_code=200, headers={})

    client.get.side_effect = send
    return factory, client.get


def test_enabled_trawl_takes_precedence_and_disabled_falls_back(monkeypatch):
    monkeypatch.setattr(metadata_proxy, "_active", SHARED)
    monkeypatch.setattr(metadata_proxy, "_trawl", TrawlRoute())
    assert metadata_proxy.locg_proxy() is SHARED
    route = TrawlRoute(enabled=True)
    metadata_proxy.activate_trawl(route)
    assert metadata_proxy.locg_proxy() is route
    # Other providers keep their own route.
    assert metadata_proxy.requires_proxy("metron.cloud") is False
    metadata_proxy.activate_trawl(TrawlRoute(enabled=False))
    assert metadata_proxy.locg_proxy() is SHARED


def test_unreadable_trawl_route_stops_locg_instead_of_falling_back(monkeypatch):
    monkeypatch.setattr(metadata_proxy, "_active", SHARED)
    monkeypatch.setattr(metadata_proxy, "_trawl", None)
    assert metadata_proxy.locg_proxy() is None


def test_trawl_without_shared_proxy_still_routes_locg(monkeypatch):
    monkeypatch.setattr(metadata_proxy, "_active", ProxySettings())
    route = TrawlRoute(enabled=True)
    monkeypatch.setattr(metadata_proxy, "_trawl", route)
    assert metadata_proxy.locg_proxy() is route
    assert route.endpoint == ("http", "trawl", 8192) and route.auth == ("", "")
    assert route.proxy().url == httpx.URL("http://trawl:8192")


@pytest.mark.parametrize(
    "data",
    [
        {"enabled": True, "host": ""},
        {"host": "http://trawl"},
        {"host": "trawl:8192"},
        {"port": 0},
        {"port": "8192"},
        {"ca_file": "certs/ca.crt"},
        {"ca_file": "/config/../etc/passwd"},
        {"ca_file": "/config/ca\n.crt"},
        {"username": "x"},
    ],
)
def test_invalid_routes_are_rejected(data):
    with pytest.raises(ValidationError):
        TrawlRoute.model_validate(data)


async def test_lookups_use_trawl_forward_proxy_and_trust_only_its_ca(trawl, curl):
    factory, get = curl
    page = await LocgPreviewReader().series("Book")
    assert page.items[0].title == "Book"
    kwargs = factory.call_args.kwargs
    assert kwargs["proxy"] == "http://trawl:8192"
    assert kwargs["proxy_auth"] is None
    assert kwargs["verify"] == trawl.ca_file
    assert kwargs["trust_env"] is False and not kwargs["allow_redirects"]
    assert get.await_args.args[0] == "https://leagueofcomicgeeks.com/comic/get_comics"


async def test_shared_proxy_keeps_system_trust(monkeypatch, curl):
    factory, _ = curl
    monkeypatch.setattr(metadata_proxy, "_active", SHARED)
    monkeypatch.setattr(metadata_proxy, "_trawl", TrawlRoute())
    await LocgPreviewReader().series("Book")
    assert factory.call_args.kwargs["verify"] is True
    assert factory.call_args.kwargs["proxy"] == "socks5h://proxy.test:1080"


async def test_missing_ca_is_a_route_problem_and_never_connects(monkeypatch, curl, tmp_path):
    factory, get = curl
    route = TrawlRoute(enabled=True, ca_file=str(tmp_path / "missing.crt"))
    monkeypatch.setattr(metadata_proxy, "_trawl", route)
    with pytest.raises(LocgProxyError, match="CA certificate"):
        await LocgPreviewReader().series("Book")
    factory.assert_not_called()
    get.assert_not_awaited()


async def test_artwork_uses_trawl_with_its_ca(trawl, monkeypatch):
    buf = io.BytesIO()
    Image.new("RGB", (170, 264)).save(buf, "JPEG")

    def cdn(request):
        return httpx.Response(
            200, stream=httpx.ByteStream(buf.getvalue()), headers={"content-type": "image/jpeg"}
        )

    factory = Mock(side_effect=lambda **kw: httpx.MockTransport(cdn))
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", factory)
    assert await LocgPreviewReader().thumbnail(1436227)
    kwargs = factory.call_args.kwargs
    assert kwargs["proxy"].url == httpx.URL("http://trawl:8192")
    assert isinstance(kwargs["verify"], ssl.SSLContext)
    assert kwargs["trust_env"] is False


async def test_artwork_with_missing_ca_never_fetches(monkeypatch, tmp_path):
    route = TrawlRoute(enabled=True, ca_file=str(tmp_path / "missing.crt"))
    monkeypatch.setattr(metadata_proxy, "_trawl", route)
    factory = Mock()
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", factory)
    assert await LocgPreviewReader().thumbnail(1436227) is None
    factory.assert_not_called()
