"""The optional reader only gets synthetic provider responses."""

import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from PIL import Image
from pydantic import SecretStr

from pullbox.config import PullboxSettings
from pullbox.core import metadata_proxy
from pullbox.providers.metadata.locg import LocgDiscovery
from pullbox.providers.metadata.locg_reader import LocgPreviewReader


async def test_card_counts_require_grouped_standard_filter_and_use_each_row(transport, monkeypatch):
    _, get = transport
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    reader = LocgPreviewReader()
    body = titles()
    body["list"] = body["list"].replace(
        "<li>",
        """<li>
        <span class="count-issues">732</span>
        <img data-src="https://s3.amazonaws.com/comicgeeks/comics/covers/medium-1436227.jpg?1790343083">""",
    )
    get.side_effect = response(body)
    row = (await reader.series("Book")).items[0]
    assert row.issue_count is None and row.cover_id == 1436227
    assert "cover_id" not in row.model_dump()
    body["configurator"]["format"] = ["1"]
    body["list"] = body["list"].replace(">732<", ">265<")
    page = await reader.standard_series("Book")
    assert page.total == 1 and page.items[0].issue_count == 265
    params = get.await_args.kwargs["params"]
    assert dict(params)["list_option"] == "series"
    assert [v for k, v in params if k == "format[]"] == ["1"]
    body["list"] = body["list"].replace(">265<", ">265+<")
    assert (await reader.standard_series("Book")).items[0].issue_count is None
    body["list"] = body["list"].replace(">265+<", ">732<")
    body["configurator"]["format"] = ["1", "3"]
    assert (await reader.standard_series("Book")).items[0].issue_count is None


async def test_card_covers_reject_foreign_paths_and_unrelated_editions(transport, monkeypatch):
    _, get = transport
    reader = LocgPreviewReader()
    body = editions()
    for key, url in (
        (3, "https://s3.amazonaws.com/comicgeeks/comics/covers/medium-3.jpg"),
        (4, "https://s3.amazonaws.com/comicgeeks/comics/covers/medium-3.jpg"),
        (5, "https://elsewhere.test/comicgeeks/comics/covers/medium-5.jpg"),
    ):
        body["list"] = body["list"].replace(
            f'data-comic="{key}">', f'data-comic="{key}"><img data-src="{url}">'
        )
    get.side_effect = response(body)
    assert [item.cover_id for item in (await reader.publications("", 42)).items] == [3, None, None]


async def test_locg_covers_load_one_at_a_time_without_losing_the_second(proxy, monkeypatch):
    active = peak = calls = 0
    buf = io.BytesIO()
    Image.new("RGB", (100, 150)).save(buf, "JPEG")

    async def cdn(request):
        nonlocal active, peak, calls
        active += 1
        calls += 1
        peak = max(active, peak)
        await asyncio.sleep(0)
        active -= 1
        return httpx.Response(
            200, stream=httpx.ByteStream(buf.getvalue()), headers={"content-type": "image/jpeg"}
        )

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kw: httpx.MockTransport(cdn))
    reader = LocgPreviewReader()
    assert all(await asyncio.gather(reader.thumbnail(1), reader.thumbnail(2), reader.thumbnail(1)))
    assert (peak, calls) == (1, 2)


@pytest.mark.parametrize(
    ("kind", "path"),
    [
        ("character_portrait", "characters/avatars/medium-94241.jpg"),
        ("creator_portrait", "people/avatars/94241.jpg"),
    ],
)
async def test_portrait_only_requests_the_expected_cdn_asset(proxy, monkeypatch, kind, path):
    buf = io.BytesIO()
    Image.new("RGB", (150, 150)).save(buf, "JPEG")
    seen = []

    def cdn(request):
        seen.append(str(request.url))
        assert "cookie" not in request.headers and "authorization" not in request.headers
        return httpx.Response(
            200, stream=httpx.ByteStream(buf.getvalue()), headers={"content-type": "image/jpeg"}
        )

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kw: httpx.MockTransport(cdn))
    reader = LocgPreviewReader()
    fetch = getattr(reader, kind)
    assert await fetch(0) is None
    assert await fetch(94241)
    assert seen == [f"https://s3.amazonaws.com/comicgeeks/{path}"]


async def test_locg_full_cover_uses_only_the_large_static_asset(proxy, monkeypatch):
    buf = io.BytesIO()
    Image.new("RGB", (700, 1050)).save(buf, "JPEG")

    def cdn(request):
        assert (
            str(request.url)
            == "https://s3.amazonaws.com/comicgeeks/comics/covers/large-1436227.jpg"
        )
        assert "cookie" not in request.headers and "authorization" not in request.headers
        return httpx.Response(
            200, stream=httpx.ByteStream(buf.getvalue()), headers={"content-type": "image/jpeg"}
        )

    factory = Mock(side_effect=lambda **kw: httpx.MockTransport(cdn))
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", factory)
    reader = LocgPreviewReader()
    assert await reader.library_cover(0) is None
    pixels = await reader.library_cover(1436227)
    with Image.open(io.BytesIO(pixels)) as image:
        assert image.size == (700, 1050)
    factory.assert_called_once()
    assert factory.call_args.kwargs["proxy"].url == proxy.proxy().url


async def test_locg_thumbnail_is_proxy_only_bounded_and_cached(proxy, monkeypatch):
    buf = io.BytesIO()
    Image.new("RGB", (170, 264)).save(buf, "JPEG")

    def cdn(request):
        assert (
            str(request.url)
            == "https://s3.amazonaws.com/comicgeeks/comics/covers/medium-1436227.jpg"
        )
        assert "cookie" not in request.headers and "authorization" not in request.headers
        return httpx.Response(
            200, stream=httpx.ByteStream(buf.getvalue()), headers={"content-type": "image/jpg"}
        )

    factory = Mock(side_effect=lambda **kw: httpx.MockTransport(cdn))
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", factory)
    reader = LocgPreviewReader()
    pixels = await reader.thumbnail(1436227)
    assert await reader.thumbnail(1436227) == pixels
    with Image.open(io.BytesIO(pixels)) as image:
        assert image.width <= 160 and image.height <= 240 and image.format == "JPEG"
    factory.assert_called_once()
    assert factory.call_args.kwargs["proxy"].url == proxy.proxy().url
    assert factory.call_args.kwargs["trust_env"] is False
    metron_only = metadata_proxy.ProxySettings(enabled=True, host="proxy.test", metron=True)
    monkeypatch.setattr(metadata_proxy, "_active", metron_only)
    assert await reader.thumbnail(1436227) == pixels
    assert await reader.thumbnail(123) is None
    factory.assert_called_once()
    monkeypatch.setattr(metadata_proxy, "_active", None)
    assert await reader.thumbnail(124) is None
    factory.assert_called_once()


@pytest.mark.parametrize("status", [302, 403, 429, 503, 200])
async def test_bad_thumbnail_never_redirects_or_serves_unverified_bytes(proxy, monkeypatch, status):
    def cdn(request):
        return httpx.Response(
            status,
            stream=httpx.ByteStream(b"not jpeg"),
            headers={"content-type": "image/jpeg", "location": "https://example.com"},
        )

    hit = Mock(side_effect=cdn)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kw: httpx.MockTransport(hit))
    reader = LocgPreviewReader()
    assert await reader.thumbnail(23) is None
    if status in (403, 429, 503):
        assert await reader.thumbnail(24) is None
    hit.assert_called_once()


def test_preview_requires_explicit_opt_in(monkeypatch):
    monkeypatch.delenv("PULLBOX_METADATA_LOCG_EXPERIMENTAL_ENABLED", raising=False)
    assert not PullboxSettings(_env_file=None).metadata_locg_experimental_enabled
    monkeypatch.setenv("PULLBOX_METADATA_LOCG_EXPERIMENTAL_ENABLED", "true")
    assert PullboxSettings(_env_file=None).metadata_locg_experimental_enabled


def configure_experiment(monkeypatch):
    from pullbox import app

    settings = app.get_runtime_settings().model_copy(
        update={
            "metadata_locg_experimental_enabled": True,
            "locg_browser_impersonation_enabled": True,
        }
    )
    monkeypatch.setattr(app, "get_runtime_settings", lambda: settings)
    return app.create_app()


def test_missing_optional_packages_leave_the_app_available(monkeypatch):
    from pullbox.providers.metadata import locg_reader

    missing = Mock(side_effect=ModuleNotFoundError)
    monkeypatch.setattr(locg_reader, "import_module", missing)
    app = configure_experiment(monkeypatch)
    missing.assert_called_once()
    assert not getattr(app.state, "locg_discovery", None)


async def test_startup_is_idle_until_explicit_search(transport, monkeypatch, async_engine):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from pullbox import app as app_module

    monkeypatch.setattr(
        app_module,
        "get_session_factory",
        lambda: async_sessionmaker(async_engine, expire_on_commit=False),
    )
    factory, get = transport
    app = configure_experiment(monkeypatch)
    source = app.state.locg_discovery
    assert not (await source.search("Example", cached_only=True)).groups
    factory.assert_not_called()
    get.side_effect = response({}, 429)
    assert (await source.search("Example")).notice
    assert factory.call_args.kwargs["impersonate"] == "chrome"
    get.assert_awaited_once()


@pytest.fixture
def proxy(monkeypatch):
    route = metadata_proxy.ProxySettings(
        enabled=True,
        host="proxy.test",
        port=1080,
        scheme="socks5",
        locg=True,
        username=SecretStr("test-user"),
        password=SecretStr("test-password"),
    )
    monkeypatch.setattr(metadata_proxy, "_active", route)
    return route


@pytest.fixture
def transport(monkeypatch, proxy):
    curl = pytest.importorskip("curl_cffi.requests")
    pytest.importorskip("selectolax.parser")
    # Exercise the longest allowed wait unless a test supplies its own sequence.
    monkeypatch.setattr("pullbox.services.locg_budget.randint", lambda low, high: high)
    factory = Mock()
    client = AsyncMock()
    factory.return_value = client
    client.__aenter__.return_value = client
    monkeypatch.setattr(curl, "AsyncSession", factory)
    return factory, client.get


def response(body, status=200, headers=None):
    async def send(*args, content_callback, **kwargs):
        content_callback(json.dumps(body).encode())
        return SimpleNamespace(status_code=status, headers=headers or {})

    return send


def titles():
    return {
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


def editions():
    return {
        "configurator": {
            "list": "search",
            "list_option": "",
            "series_id": "42",
            "extendable": 1,
            "result_count": 50,
        },
        "list": """<ul id="comic-list-issues">
<li data-comic="3"><div class="title"><a href="/comic/3/book">Book Annual #1</a></div></li>
<li data-comic="4"><div class="title"><a href="/comic/4/book">Book Omnibus HC</a></div></li>
<li data-comic="5" data-parent="3"><div class="title">
<a href="/comic/3/book?variant=5">Book Annual #1</a></div></li>
</ul>""",
        "count": 3,
    }


async def test_group_then_scoped_page_are_paced_proxied_and_cached(transport, proxy, monkeypatch):
    from curl_cffi import CurlOpt

    factory, get = transport
    draw = Mock(side_effect=[30, 15, 22, 10])
    monkeypatch.setattr("pullbox.services.locg_budget.randint", draw)
    wait = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", wait)
    reader = LocgPreviewReader(clock=lambda: 0)
    discovery = LocgDiscovery(reader)
    get.side_effect = response(titles())

    async def switch(delay):
        assert delay == 15
        get.side_effect = response(editions())

    wait.side_effect = switch
    assert not (await discovery.search("Book", cached_only=True)).groups
    result = await discovery.search("Book")
    assert result.groups[0].series.publisher == "Press"
    assert result.groups[0].series.slug == "book"
    assert result.groups[0].series.year == 2026
    page = result.groups[0].publications
    assert page.more and page.total == 50
    assert [row.format_label for row in page.items] == ["Annual", "Omnibus", None]
    assert await discovery.search("BOOK") == result
    assert draw.call_count == 4
    assert reader.spacing_remaining == 22
    wait.assert_awaited_once()
    assert get.await_count == 2
    assert [dict(call.kwargs["params"])["series_id"] for call in get.await_args_list] == ["0", "42"]
    params = get.await_args_list[1].kwargs["params"]
    assert dict(params)["title"] == ""
    assert [value for key, value in params if key == "format[]"] == ["3", "4", "6"]
    factory.assert_called_once()
    factory.return_value.close.assert_not_awaited()
    await discovery.aclose()
    await discovery.aclose()
    factory.return_value.close.assert_awaited_once()
    for call in factory.call_args_list:
        assert call.kwargs["proxy"] == "socks5h://proxy.test:1080"
        assert call.kwargs["proxy_auth"] == proxy.auth
        assert call.kwargs["curl_options"][CurlOpt.NOPROXY] == b""
        assert not call.kwargs["allow_redirects"]
        assert not call.kwargs["trust_env"]
        assert not call.kwargs["retry"]


async def test_explicit_direct_route_ignores_environment_for_metadata_and_artwork(
    monkeypatch, transport, proxy
):
    from curl_cffi import CurlOpt

    factory, get = transport
    get.side_effect = response(titles())
    monkeypatch.setenv("HTTPS_PROXY", "http://ignored.test")
    monkeypatch.setattr(metadata_proxy, "_active", metadata_proxy.ProxySettings())
    monkeypatch.setattr(metadata_proxy, "_locg_enabled", True)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    reader = LocgPreviewReader()
    await reader.series("Book")
    options = factory.call_args.kwargs
    assert not options.get("proxy") and not options.get("proxy_auth")
    assert options["curl_options"][CurlOpt.PROXY] == b""
    assert options["verify"] is True and not options["trust_env"]
    assert not options["allow_redirects"] and not options["retry"]
    cdn = Mock(side_effect=lambda **kw: httpx.MockTransport(lambda r: httpx.Response(404)))
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", cdn)
    await reader.library_cover(123)
    cdn.assert_called_once_with(proxy=None, verify=True, trust_env=False)

    metadata_proxy.activate(proxy)
    await reader.series("Book")
    factory.return_value.close.assert_awaited_once()
    assert factory.call_args.kwargs["proxy"] == "socks5h://proxy.test:1080"
    await reader.library_cover(124)
    assert cdn.call_args.kwargs["proxy"].url == proxy.proxy().url


@pytest.mark.parametrize("broken", ["_active", "_trawl"])
async def test_enabled_locg_does_not_go_direct_if_route_is_unreadable(
    monkeypatch, transport, broken
):
    factory, _ = transport
    monkeypatch.setattr(metadata_proxy, "_locg_enabled", True)
    monkeypatch.setattr(metadata_proxy, broken, None)
    reader = LocgPreviewReader()
    with pytest.raises(RuntimeError, match="route"):
        await reader.series("Book")
    assert await reader.thumbnail(123) is None
    factory.assert_not_called()


async def test_provider_disable_during_wait_stops_queued_request(monkeypatch, transport):
    factory, get = transport
    monkeypatch.setattr(metadata_proxy, "_locg_enabled", True)
    get.side_effect = response(titles())
    reader = LocgPreviewReader()
    await reader.series("Book")

    async def disable(delay):
        metadata_proxy.activate_locg(False)

    monkeypatch.setattr(asyncio, "sleep", disable)
    with pytest.raises(RuntimeError, match="Enable LOCG"):
        await reader.series("Other")
    assert get.await_count == 1
    factory.return_value.close.assert_awaited_once()
    assert await reader.thumbnail(123) is None


@pytest.mark.parametrize("route", [None, metadata_proxy.ProxySettings()])
async def test_missing_or_disabled_proxy_never_connects_without_opt_in(monkeypatch, route):
    monkeypatch.setattr(metadata_proxy, "_active", route)
    with pytest.raises(RuntimeError, match="proxy"):
        await LocgPreviewReader().series("Book")


async def test_other_provider_proxy_is_not_permission_to_contact_locg(monkeypatch, transport):
    factory, _ = transport
    metron_only = metadata_proxy.ProxySettings(enabled=True, host="proxy.test", metron=True)
    monkeypatch.setattr(metadata_proxy, "_active", metron_only)
    result = await LocgDiscovery(LocgPreviewReader()).search("Book")
    assert "Metadata proxy" in result.notice
    factory.assert_not_called()
    assert metadata_proxy.requires_proxy("metron.cloud")


async def test_proxy_is_rechecked_after_wait(monkeypatch, transport):
    factory, get = transport
    get.side_effect = response(titles())
    reader = LocgPreviewReader()
    await reader.series("Book")

    async def disable(delay):
        monkeypatch.setattr(metadata_proxy, "_active", None)

    monkeypatch.setattr(asyncio, "sleep", disable)
    with pytest.raises(RuntimeError, match="proxy"):
        await reader.publications("Book", 42)
    assert get.await_count == 1
    factory.return_value.close.assert_awaited_once()


async def test_session_does_not_cross_proxy_credentials(transport, proxy, monkeypatch):
    factory, get = transport
    get.side_effect = response(titles())
    first = factory.return_value
    reader = LocgPreviewReader(browser_profile=True)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    await reader.series("Book")
    updated = proxy.model_copy(update={"password": SecretStr("new-test-password")})
    monkeypatch.setattr(metadata_proxy, "_active", updated)
    second = AsyncMock()
    second.__aenter__.return_value = second
    second.get.side_effect = response(titles())
    factory.return_value = second
    await reader.series("Other")
    first.close.assert_awaited_once()
    get.assert_awaited_once()
    second.get.assert_awaited_once()
    assert factory.call_count == 2
    assert factory.call_args.kwargs["proxy_auth"] == updated.auth
    assert factory.call_args.kwargs["impersonate"] == "chrome"
    await reader.aclose()
    second.close.assert_awaited_once()


async def test_close_error_cannot_replace_denial(transport):
    from pullbox.providers.metadata.locg import LocgDeniedError

    factory, get = transport
    factory.return_value.close.side_effect = RuntimeError("private proxy details")
    get.side_effect = response({}, 403)
    with pytest.raises(LocgDeniedError, match="HTTP 403") as denied:
        await LocgPreviewReader().series("Book")
    assert "private" not in str(denied.value)
    factory.return_value.close.assert_awaited_once()


async def test_cancelled_lookup_retires_session(transport):
    factory, get = transport
    get.side_effect = asyncio.CancelledError
    reader = LocgPreviewReader()
    with pytest.raises(asyncio.CancelledError):
        await reader.series("Book")
    factory.return_value.close.assert_awaited_once()


@pytest.mark.parametrize("status", [302, 401, 403, 429, 503])
async def test_denial_stops_even_queued_searches(transport, status):
    _, get = transport
    get.side_effect = response({}, status)
    discovery = LocgDiscovery(LocgPreviewReader())
    results = await asyncio.gather(discovery.search("Book"), discovery.search("Other"))
    assert all(r.notice and not r.groups for r in results)
    assert get.await_count == 1


@pytest.mark.parametrize("bad", ["parent", "variant", "count", "host", "id", "challenge"])
async def test_unverified_response_stops_the_session(transport, bad):
    _, get = transport
    body = editions()
    if bad == "parent":
        body["configurator"]["series_id"] = 43
    elif bad == "variant":
        body["list"] = body["list"].replace("variant=5", "variant=9")
    elif bad == "count":
        body["count"] = 2
    elif bad == "host":
        body["list"] = body["list"].replace("/comic/4", "https://other.test/comic/4")
    elif bad == "id":
        body["list"] = body["list"].replace('data-comic="3"', 'data-comic="0"')
    else:
        body = "<html>Checking your browser</html>"
    get.side_effect = response(body)
    reader = LocgPreviewReader()
    with pytest.raises(RuntimeError):
        await reader.publications("Book", 42)
    with pytest.raises(RuntimeError):
        await reader.series("Book")
    assert get.await_count == 1


async def test_series_catalog_is_unfiltered_paced_and_not_a_search(monkeypatch, transport):
    _, get = transport
    body = editions()
    body["configurator"] = {
        "list": "series",
        "series_id": "42",
        "list_mode_offset": 75,
        "extendable": 0,
    }
    body["result_count"] = "78"
    wait = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", wait)
    reader = LocgPreviewReader(clock=lambda: 0)
    get.side_effect = response(titles())
    await reader.series("Book Annual")
    get.side_effect = response(body)
    page = await reader.catalog(42, 75)
    wait.assert_awaited_once_with(30)
    assert page.offset == 75 and not page.more and page.total == 78
    assert page.items[-1].variant_of == 3
    params = dict(get.await_args.kwargs["params"])
    assert params["list"] == "series" and params["series_id"] == "42"
    assert params["list_mode_offset"] == "75" and "title" not in params and "format[]" not in params


@pytest.mark.parametrize(
    "change",
    [{"series_id": 99}, {"list": "search"}, {"list_mode_offset": "10"}, {"result_count": "4"}],
)
async def test_catalog_rejects_mismatched_envelope(transport, change):
    _, get = transport
    body = editions()
    body["configurator"] = {
        "list": "series",
        "series_id": 42,
        "extendable": "0",
        "result_count": 3,
        **change,
    }
    get.side_effect = response(body)
    with pytest.raises(RuntimeError):
        await LocgPreviewReader().catalog(42, 0)


def large_search(count):
    body = titles()
    body["count"] = body["series_count"] = body["configurator"]["result_count"] = count
    rows = "".join(
        f'<li><div class="title"><a href="/comics/series/{i}/book">private-response</a></div></li>'
        for i in range(1, count + 1)
    )
    body["list"] = f'<ul id="comic-list-titles">{rows}</ul>'
    return body


def large_publications(count):
    body = editions()
    body["count"] = count
    body["configurator"].update(extendable=0, result_count=count)
    rows = "".join(
        f'<li data-comic="{i}"><div class="title">'
        f'<a href="/comic/{i}/book">Book #{i}</a></div></li>'
        for i in range(1, count + 1)
    )
    body["list"] = f'<ul id="comic-list-issues">{rows}</ul>'
    return body


def lazy_catalog(offset, size, variants, more):
    body = editions()
    body["count"] = size
    body["configurator"].update(
        list="series",
        lazy=1,
        list_mode_limit=300,
        list_mode_offset=str(offset),
        result_count=str(size),
        extendable=int(more),
    )
    rows = []
    for index in range(size):
        key = offset + index + 1
        base = offset + 1 if index >= size - variants else key
        variant = f"?variant={key}" if key != base else ""
        rows.append(
            f'<li data-comic="{key}"><div class="title">'
            f'<a href="/comic/{base}/book{variant}">Book #{base}</a></div></li>'
        )
    body["list"] = '<ul id="comic-list-issues">' + "".join(rows) + "</ul>"
    return body


async def test_link_gets_the_next_request_after_inflight_background_catalog(transport, monkeypatch):
    from pullbox.core.metadata_scheduling import background_sync
    from pullbox.providers.metadata.locg import LocgPausedError, SeriesHit

    _, get = transport
    started, release = asyncio.Event(), asyncio.Event()
    delays = []
    now = 0

    async def send(*args, **kwargs):
        series_id = dict(kwargs["params"])["series_id"]
        if series_id == "42":
            started.set()
            await release.wait()
        page = lazy_catalog(0, 1, 0, False)
        page["configurator"]["series_id"] = series_id
        return await response(page)(*args, **kwargs)

    async def advance(seconds):
        nonlocal now
        delays.append(seconds)
        now += seconds

    monkeypatch.setattr("pullbox.providers.metadata.locg_reader.wait_for_spacing", advance)
    get.side_effect = send
    reader = LocgPreviewReader(clock=lambda: now)
    discovery = LocgDiscovery(reader)
    with background_sync():
        task = asyncio.create_task(
            discovery.editor_issue(SeriesHit(id=42, title="Book"), "1", "1", "binding")
        )
    await asyncio.wait_for(started.wait(), 2)
    link = asyncio.create_task(discovery.linked_catalog(SeriesHit(id=43, title="Other"), 1))
    try:
        await asyncio.sleep(0)
        assert not task.done() and not link.done() and get.await_count == 1
        release.set()
        with pytest.raises(LocgPausedError) as deferred:
            await task
        assert deferred.value.priority and not deferred.value.hourly
        await link
        assert delays == [30]
        assert [dict(c.kwargs["params"])["series_id"] for c in get.await_args_list] == ["42", "43"]
    finally:
        release.set()
        await asyncio.gather(task, link, return_exceptions=True)
        await reader.aclose()


async def test_catalog_keeps_precise_release_days_without_requesting_details(transport):
    from datetime import date

    _, get = transport
    data = lazy_catalog(0, 3, 0, False)
    for number, label in enumerate(
        (
            '<span class="date" data-date="1773187200"></span>',
            '<time datetime="2026-03-12">Mar 12</time>',
            '<span class="date">2026</span>',
        ),
        1,
    ):
        data["list"] = data["list"].replace(
            f'book">Book #{number}</a>', f'book">Book #{number}</a>{label}'
        )
    get.side_effect = response(data)
    page = await LocgPreviewReader().catalog(42, 0)
    assert [row.store_date for row in page.items] == [date(2026, 3, 11), date(2026, 3, 12), None]
    get.assert_awaited_once()


async def catalog_preview(transport, monkeypatch):
    from pullbox.providers.metadata.locg import SeriesHit, SeriesPage

    _, get = transport
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    reader = LocgPreviewReader()
    series = SeriesPage(
        total=2, items=(SeriesHit(id=42, title="Book"), SeriesHit(id=43, title="Other"))
    )
    monkeypatch.setattr(reader, "series", AsyncMock(return_value=series))
    from pullbox.providers.metadata.locg import PublicationPage

    monkeypatch.setattr(
        reader,
        "publications",
        AsyncMock(return_value=PublicationPage(series_id=42, items=(), total=0)),
    )
    discovery = LocgDiscovery(reader)
    await discovery.search("Book")
    return discovery, get


async def test_lazy_catalog_advances_by_raw_rows_not_page_result_counts(transport, monkeypatch):
    from pullbox.providers.metadata.locg import CatalogPreviewError

    discovery, get = await catalog_preview(transport, monkeypatch)
    # Same raw/variant counts and terminal reset as The Spectacular Spider-Man.
    get.side_effect = response(lazy_catalog(0, 141, 77, True))
    first = await discovery.catalog("Book", 42, 1)
    assert first.has_next and not first.complete and len(first.items) == 64
    get.side_effect = response(lazy_catalog(141, 142, 93, True))
    second = await discovery.catalog("Book", 42, 2)
    assert second.has_next and not second.complete and len(second.items) == 49
    assert second.issue_count == 113 and second.variant_count == 170
    get.side_effect = response(lazy_catalog(283, 142, 89, True))
    third = await discovery.catalog("Book", 42, 3)
    get.side_effect = response(lazy_catalog(425, 142, 100, True))
    fourth = await discovery.catalog("Book", 42, 4)
    terminal = lazy_catalog(567, 170, 94, False)
    terminal["configurator"]["list_mode_offset"] = 0
    get.side_effect = response(terminal)
    last = await discovery.catalog("Book", 42, 5)
    assert not last.has_next and not last.complete
    assert "All available pages" in last.notice
    assert last.issue_count == 284 and last.variant_count == 453
    for number, expected in enumerate([first, second, third, fourth, last], 1):
        assert (await discovery.catalog("Book", 42, number)).items == expected.items
    with pytest.raises(CatalogPreviewError, match="no more pages"):
        await discovery.catalog("Book", 42, 6)
    assert [dict(c.kwargs["params"])["list_mode_offset"] for c in get.await_args_list] == [
        "0",
        "141",
        "283",
        "425",
        "567",
    ]


@pytest.mark.parametrize(
    "problem",
    [
        "overlap",
        "missing_offset",
        "nonzero",
        "more",
        "empty",
        "wrong_parent",
        "not_lazy",
        "missing_count",
        "bad_count",
        "wrong_total",
    ],
)
async def test_lazy_catalog_rejects_unverified_terminal_reset(transport, monkeypatch, problem):
    from pullbox.providers.metadata.locg import CatalogPreviewError

    discovery, get = await catalog_preview(transport, monkeypatch)
    get.side_effect = response(lazy_catalog(0, 3, 1, True))
    first = await discovery.catalog("Book", 42, 1)
    last = lazy_catalog(
        0 if problem == "overlap" else 3, 0 if problem == "empty" else 2, 0, problem == "more"
    )
    cfg = last["configurator"]
    cfg["list_mode_offset"] = 0
    if problem == "missing_offset":
        del cfg["list_mode_offset"]
    elif problem == "nonzero":
        cfg["list_mode_offset"] = 1
    elif problem == "wrong_parent":
        cfg["series_id"] = 43
    elif problem == "not_lazy":
        cfg.update(lazy=0, result_count=5)
    elif problem == "missing_count":
        del cfg["result_count"]
    elif problem == "bad_count":
        cfg["result_count"] = 3
    elif problem == "wrong_total":
        last["result_count"] = 6
    get.side_effect = response(last)
    with pytest.raises(CatalogPreviewError):
        await discovery.catalog("Book", 42, 2)
    assert await discovery.catalog("Book", 42, 1) == first
    assert get.await_count == 2


@pytest.mark.parametrize("total", [3, 4, 5])
async def test_lazy_catalog_keeps_independent_total_strict(transport, total):
    from pullbox.providers.metadata.locg import CatalogPreviewError

    _, get = transport
    body = lazy_catalog(2, 2, 0, False)
    body["result_count"] = total
    get.side_effect = response(body)
    reader = LocgPreviewReader()
    if total == 4:
        assert (await reader.catalog(42, 2)).total == total
    else:
        with pytest.raises(CatalogPreviewError):
            await reader.catalog(42, 2)
    get.assert_awaited_once()


@pytest.mark.parametrize("problem", ["offset", "count", "duplicate", "missing_offset", "empty"])
async def test_lazy_catalog_keeps_rejecting_bad_rows_and_cursors(transport, problem):
    from pullbox.providers.metadata.locg import CatalogPreviewError

    _, get = transport
    body = lazy_catalog(0, 3, 0, True)
    if problem == "offset":
        body["configurator"]["list_mode_offset"] = 1
    elif problem == "count":
        body["configurator"]["result_count"] = 2
    elif problem == "duplicate":
        body["list"] = body["list"].replace('data-comic="2"', 'data-comic="1"')
        body["list"] = body["list"].replace("/comic/2/", "/comic/1/")
    elif problem == "missing_offset":
        del body["configurator"]["list_mode_offset"]
    else:
        body = lazy_catalog(0, 0, 0, True)
    get.side_effect = response(body)
    with pytest.raises(CatalogPreviewError):
        await LocgPreviewReader().catalog(42, 0)
    get.assert_awaited_once()


@pytest.mark.parametrize(
    "operation,stage",
    [
        ("Search", "series_row"),
        ("Issue counts", "series_row"),
        ("Editions", "publication_row"),
        ("Catalog", "publication_row"),
    ],
)
async def test_list_failure_identifies_bad_row_without_exposing_data(
    transport, monkeypatch, operation, stage
):
    from pullbox.providers.metadata import locg_reader
    from pullbox.providers.metadata.locg import CatalogPreviewError

    _, get = transport
    log = Mock()
    monkeypatch.setattr(locg_reader, "logger", log)
    reader = LocgPreviewReader()
    grouped = operation in ("Search", "Issue counts")
    body = large_search(3) if grouped else large_publications(3)
    if operation == "Catalog":
        body["configurator"]["list"] = "series"
    body["list"] = body["list"].replace("/2/book", "/private-response/book")
    get.side_effect = response(body)
    with pytest.raises(CatalogPreviewError) as error:
        if operation == "Search":
            await reader.series("private-query")
        elif operation == "Issue counts":
            await reader.standard_series("private-query")
        elif operation == "Editions":
            await reader.publications("", 42)
        else:
            await reader.catalog(42, 0)
    log.warning.assert_called_once()
    assert log.warning.call_args.args == ("locg_list_failed",)
    fields = log.warning.call_args.kwargs
    assert (fields["operation"], fields["stage"], fields["row_number"]) == (operation, stage, 2)
    assert fields["http_status"] == 200 and fields["observed_bytes"] == len(json.dumps(body))
    assert fields["reported_rows"] == fields["observed_rows"] == 3
    assert fields["locg_series_id"] == (None if grouped else 42)
    assert fields["offset"] == (0 if operation == "Catalog" else None)
    assert "private" not in str(log.mock_calls) + str(error.value)
    with pytest.raises(CatalogPreviewError, match="stopped"):
        await reader.series("Other")
    get.assert_awaited_once()


@pytest.mark.parametrize(
    "case,stage,reason",
    [
        ("transport", "transport", "transport_error"),
        ("html", "json", "unexpected_markup"),
        ("json", "json", "invalid_json"),
        ("missing", "envelope", "missing_field"),
        ("counts", "series_count", "count_mismatch"),
        ("duplicate", "page", "duplicate_ids"),
        ("year", "series_row", "validation_error"),
    ],
)
async def test_search_failure_diagnostics_explain_the_stage_safely(
    transport, monkeypatch, case, stage, reason
):
    from pullbox.providers.metadata import locg_reader
    from pullbox.providers.metadata.locg import CatalogPreviewError

    _, get = transport
    log = Mock()
    monkeypatch.setattr(locg_reader, "logger", log)
    body = titles()
    if case == "missing":
        del body["configurator"]
    elif case == "counts":
        body["series_count"] = 42
    elif case == "duplicate":
        body = large_search(2)
        body["list"] = body["list"].replace("/2/book", "/1/book")
    elif case == "year":
        body["list"] = body["list"].replace("2026", "0000")
    body["private-key"] = "private-content"
    raw = json.dumps(body).encode()
    if case == "html":
        raw = b"  <html>private-content</html>"
    elif case == "json":
        raw = b'{"private-key":'

    async def send(*args, content_callback, **kwargs):
        if case == "transport":
            raise RuntimeError("private-credentials")
        content_callback(raw)
        return SimpleNamespace(status_code=200)

    get.side_effect = send
    reader = LocgPreviewReader()
    with pytest.raises(CatalogPreviewError) as error:
        await reader.series("private-query")
    log.warning.assert_called_once()
    fields = log.warning.call_args.kwargs
    assert (fields["stage"], fields["reason"]) == (stage, reason)
    assert fields["http_status"] == (None if case == "transport" else 200)
    if case == "counts":
        assert fields["series_count"] == 42 and fields["reported_total"] == 1
    if case == "duplicate":
        assert fields["distinct_ids"] == 1 and fields["observed_rows"] == 2
    if case == "year":
        assert fields["validation_field"] == "year"
        assert fields["validation_code"] == "greater_than_equal"
    assert "private" not in str(log.mock_calls) + str(error.value)
    get.assert_awaited_once()


async def test_extendable_search_with_page_sized_total_keeps_rows_and_counts(
    transport, monkeypatch
):
    _, get = transport
    wait = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", wait)
    source = LocgDiscovery(LocgPreviewReader(clock=lambda: 0))
    body = large_search(300)
    body["configurator"]["extendable"] = 1
    body["list"] = body["list"].replace("private-response", "Of the Earth", 1)
    get.side_effect = response(body)

    result = await source.search("Of the Earth")
    assert len(result.groups) == 300
    assert "Narrow your search" in result.notice
    assert result.groups[0].publications is None
    assert (await source.search("Of the Earth", cached_only=True)).groups == result.groups
    get.assert_awaited_once()

    body["configurator"]["format"] = ["1"]
    body["list"] = body["list"].replace("<li>", '<li><span class="count-issues">6</span>', 1)
    assert await source.series_counts(result.count_ticket) == {1: 6}
    assert get.await_count == 2
    wait.assert_awaited_once_with(20)


async def test_extendable_editions_can_report_page_size_but_catalog_cannot(transport, monkeypatch):
    from pullbox.providers.metadata.locg import CatalogPreviewError

    _, get = transport
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    reader = LocgPreviewReader()
    body = editions()
    body["configurator"]["result_count"] = body["count"]
    get.side_effect = response(body)
    page = await reader.publications("", 42)
    assert page.more and page.total == len(page.items) == 3
    assert page.items[-1].variant_of == 3

    body["configurator"]["list"] = "series"
    with pytest.raises(CatalogPreviewError, match="another page after all 3"):
        await reader.catalog(42, 0)
    assert get.await_count == 2


@pytest.mark.parametrize("echo", [300, 0, None])
async def test_search_continuation_uses_raw_offset_once_and_retains_first_page(
    transport, monkeypatch, echo
):
    from pullbox.providers.metadata.locg import CatalogPreviewError

    _, get = transport
    wait = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", wait)
    source = LocgDiscovery(LocgPreviewReader(clock=lambda: 0))
    first = large_search(300)
    first["configurator"]["extendable"] = 1
    get.side_effect = response(first)
    initial = await source.search("Earth", series_only=True)
    assert initial.more_ticket
    cached = await source.search("Earth", cached_only=True)
    assert cached.more_ticket == initial.more_ticket
    with pytest.raises(CatalogPreviewError):
        await source.more_series("Another", initial.more_ticket)
    get.assert_awaited_once()
    second = titles()
    second["list"] = second["list"].replace("/42/book", "/301/book")
    if echo is not None:
        second["configurator"]["list_mode_offset"] = echo
    get.side_effect = response(second)
    combined = await source.more_series("Earth", initial.more_ticket)
    assert [g.series.id for g in combined.groups] == list(range(1, 302))
    assert source.link_series("Earth", 301)[0].title == "Book"
    assert not combined.more_ticket and not combined.count_ticket
    params = dict(get.await_args.kwargs["params"])
    assert params["list"] == "search" and params["list_mode_offset"] == "300"
    assert params["title"] == "Earth" and params["list_option"] == "series"
    with pytest.raises(CatalogPreviewError):
        await source.more_series("Earth", initial.more_ticket)
    assert get.await_count == 2
    wait.assert_awaited_once_with(20)


@pytest.mark.parametrize("echo,more", [(0, True), (12, False), ("invalid", False)])
async def test_search_continuation_rejects_an_unrelated_offset(transport, echo, more):
    from pullbox.providers.metadata.locg import CatalogPreviewError

    _, get = transport
    body = titles()
    body["configurator"].update(list_mode_offset=echo, extendable=int(more))
    get.side_effect = response(body)
    with pytest.raises(CatalogPreviewError, match="page offset"):
        await LocgPreviewReader().series("Earth", offset=300)
    get.assert_awaited_once()


@pytest.mark.parametrize("size,total", [(0, 0), (0, 1), (2, 1)])
async def test_extendable_search_rejects_empty_or_underreported_pages(transport, size, total):
    from pullbox.providers.metadata.locg import CatalogPreviewError

    _, get = transport
    body = large_search(size)
    body["configurator"].update(extendable=1, result_count=total)
    body["series_count"] = total
    get.side_effect = response(body)
    with pytest.raises(CatalogPreviewError):
        await LocgPreviewReader().series("Book")
    get.assert_awaited_once()


@pytest.mark.parametrize("size", [201, 1000])
async def test_large_search_and_edition_responses_are_validated_and_cached(transport, size):
    _, get = transport
    get.side_effect = response(large_search(size))
    discovery = LocgDiscovery(LocgPreviewReader())
    search = await discovery.search("Book", series_only=True)
    assert len(search.groups) == size and search.groups[-1].series.id == size
    assert (await discovery.search("Book", cached_only=True)).groups == search.groups
    get.assert_awaited_once()
    assert len((await LocgPreviewReader().standard_series("Book")).items) == size
    body = large_publications(size)
    get.side_effect = response(body)
    editions_page = await LocgPreviewReader().publications("Book", 42)
    assert len(editions_page.items) == editions_page.total == size

    body["configurator"]["list"] = "series"
    result = await LocgPreviewReader().catalog(42, 0)
    assert len(result.items) == result.total == size
    assert result.items[-1].id == size
    assert get.await_count == 4


@pytest.mark.parametrize("operation", ["Search", "Issue counts", "Editions", "Catalog"])
async def test_row_ceiling_skips_one_lookup_with_safe_diagnostics(
    transport, monkeypatch, operation
):
    from pullbox.providers.metadata import locg_reader
    from pullbox.providers.metadata.locg import CatalogPreviewError

    _, get = transport
    log = Mock()
    monkeypatch.setattr(locg_reader, "logger", log)
    wait = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", wait)
    reader = LocgPreviewReader(clock=lambda: 1.0)
    body = (
        large_search(1001) if operation in ("Search", "Issue counts") else large_publications(1001)
    )
    if operation == "Catalog":
        body["configurator"]["list"] = "series"
    get.side_effect = response(body)
    with pytest.raises(CatalogPreviewError, match="1,000") as exc:
        if operation == "Search":
            await reader.series("private-query")
        elif operation == "Issue counts":
            await reader.standard_series("private-query")
        elif operation == "Editions":
            await reader.publications("", 42)
        else:
            await reader.catalog(42, 0)
    if operation in ("Search", "Issue counts"):
        assert "narrow" in str(exc.value).lower()
    elif operation == "Editions":
        assert "edition list" in str(exc.value) and "narrow" not in str(exc.value).lower()
    else:
        assert "catalog page" in str(exc.value)
    log.warning.assert_called_once()
    assert log.warning.call_args.args == ("locg_response_row_limit",)
    fields = log.warning.call_args.kwargs
    assert fields["operation"] == operation
    assert fields["reported_rows"] == fields["observed_rows"] == 1001
    assert fields["row_limit"] == 1000 and fields["http_status"] == 200
    assert "private" not in str(log.mock_calls) + str(exc.value)
    get.assert_awaited_once()
    get.side_effect = response(titles())
    assert (await reader.series("Other")).items[0].id == 42
    wait.assert_awaited_once_with(20)
    assert get.await_count == 2


async def test_oversize_editions_keep_series_and_explain_the_limit(transport, monkeypatch):
    _, get = transport
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    reader = LocgDiscovery(LocgPreviewReader())
    get.side_effect = response(titles())
    await reader.search("Book", series_only=True)
    get.side_effect = response(large_publications(1001))
    for _ in range(2):
        result = await reader.search("Book", selected=42)
        assert result.groups[0].series.id == 42 and not result.groups[0].editions
        assert "1,000" in result.notice and "edition list" in result.notice
    assert get.await_count == 2


async def test_catalog_rejects_a_bad_identity_beyond_the_first_display_page(transport):
    _, get = transport
    body = large_publications(201)
    body["configurator"]["list"] = "series"
    body["list"] = body["list"].replace("/comic/201/", "/comic/1/")
    get.side_effect = response(body)
    with pytest.raises(RuntimeError, match="identity"):
        await LocgPreviewReader().catalog(42, 0)
    get.assert_awaited_once()


@pytest.mark.parametrize(
    "total,more,duplicate,reason",
    [
        (3, 0, True, "3 rows but only 2 distinct publication IDs"),
        (2, 0, False, "3 rows exceed the reported total of 2"),
        (5, 0, False, "no next page after 3 of 5 rows"),
        (3, 1, False, "another page after all 3 reported rows"),
        (5, 0, True, "no next page after 3 of 5 rows"),
    ],
)
async def test_catalog_validation_explains_bad_totals_and_duplicates(
    transport, total, more, duplicate, reason
):
    from pullbox.providers.metadata.locg import CatalogPreviewError

    _, get = transport
    data = editions()
    data["configurator"].update(list="series", result_count=total, extendable=more)
    data["list"] = data["list"].replace("Book", "private-response")
    if duplicate:
        data["list"] = data["list"].replace('data-comic="4"', 'data-comic="3"')
        data["list"] = data["list"].replace("/comic/4/", "/comic/3/")
    get.side_effect = response(data)
    reader = LocgPreviewReader()
    with pytest.raises(CatalogPreviewError) as error:
        await reader.catalog(42, 0)
    message = str(error.value)
    assert reason in message
    assert ("distinct publication IDs" in message) == duplicate
    assert "1 variant" in message
    assert "private-response" not in message
    with pytest.raises(CatalogPreviewError, match="stopped"):
        await reader.catalog(42, 0)
    get.assert_awaited_once()


@pytest.mark.parametrize(
    "failure,description",
    [
        ("denied", "HTTP 403"),
        ("count_mismatch", "page count"),
        ("total", "total"),
        ("identity", "identity"),
        ("challenge", "expected response"),
        ("offset", "page offset"),
    ],
)
async def test_catalog_stops_with_safe_specific_reason(transport, failure, description):
    from pullbox.providers.metadata.locg import CatalogPreviewError

    _, get = transport
    data = editions()
    data["configurator"] = {"list": "series", "series_id": 42, "extendable": "0", "result_count": 3}
    data["private"] = "private-response"
    if failure == "count_mismatch":
        data["count"] = 1001
    elif failure == "total":
        data["result_count"] = 4
    elif failure == "identity":
        data["list"] = data["list"].replace("variant=5", "variant=9")
    elif failure == "challenge":
        data = "private-response"
    elif failure == "offset":
        data["configurator"]["list_mode_offset"] = 99
    get.side_effect = response(data, 403 if failure == "denied" else 200)
    reader = LocgPreviewReader()
    with pytest.raises(CatalogPreviewError, match=description) as error:
        await reader.catalog(42, 0)
    assert "private-response" not in str(error.value)
    with pytest.raises(RuntimeError):
        await reader.catalog(43, 0)
    get.assert_awaited_once()


async def test_rolling_limit_is_shared_across_queries_and_recovers(monkeypatch, transport):
    _, get = transport
    get.side_effect = response(titles())
    now = 0
    wait = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", wait)
    reader = LocgPreviewReader(clock=lambda: now)
    for i in range(120):
        await reader.series(f"Book {i}")
        now += 25
    now = 3599
    with pytest.raises(RuntimeError, match="hourly"):
        await reader.series("More")
    assert get.await_count == 120
    now = 3600
    await reader.series("More")
    assert get.await_count == 121
    with pytest.raises(RuntimeError, match="hourly"):
        await reader.series("Another")
    wait.assert_not_awaited()


@pytest.mark.parametrize(
    "status,header,delay", [(429, "2700", 2700), (429, "1", 900), (503, None, 300)]
)
async def test_cooldown_keeps_the_parent_and_allows_explicit_retry(
    monkeypatch, transport, status, header, delay
):
    _, get = transport
    now = 0
    reader = LocgPreviewReader(clock=lambda: now)
    source = LocgDiscovery(reader, clock=lambda: now)
    get.side_effect = response(titles())

    async def pause(seconds):
        nonlocal now
        now += seconds
        get.side_effect = response({}, status, {"Retry-After": header})

    monkeypatch.setattr(asyncio, "sleep", pause)
    initial = await source.search("Book")
    assert initial.groups[0].series.id == 42 and "paused" in initial.notice
    assert not initial.groups[0].failed
    assert (await source.search("Book", cached_only=True)).groups
    now += delay - 1
    assert "paused" in (await source.search("Different")).notice
    assert get.await_count == 2
    now += 1
    get.side_effect = response(editions())
    retry = await source.search("Book", selected=42)
    assert retry.groups[0].publications.total == 50
    assert get.await_count == 3


async def test_limit_keeps_verified_editions_and_counts_failed_attempts(monkeypatch, proxy):
    from pullbox.providers.metadata import locg_reader
    from pullbox.providers.metadata.locg import Publication, PublicationPage, SeriesHit, SeriesPage

    now = 0
    reader = LocgPreviewReader(clock=lambda: now)
    source = LocgDiscovery(reader, clock=lambda: now)
    fetch = AsyncMock(return_value=b"ok")
    monkeypatch.setattr(locg_reader, "_fetch", fetch)
    series = SeriesPage(items=(SeriesHit(id=42, title="Book"),), total=1)
    page = PublicationPage(
        series_id=42, items=(Publication(id=52, title="Book Annual #1"),), total=1
    )
    monkeypatch.setattr(
        locg_reader,
        "_parse",
        lambda _, key, offset, *, operation, diagnostics: series if key is None else page,
    )
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    cached = await source.search("Book")
    # Two requests populated the cache. Leave one slot for the failed attempt.
    for i in range(117):
        now += 10
        await reader.series(f"Book {i}")
    fetch.side_effect = TimeoutError("private proxy failure")
    now += 10
    failure = await source.search("Unavailable")
    assert "paused" in failure.notice and "private" not in failure.notice
    now += 301
    assert "hourly" in (await source.search("New")).notice
    assert await source.search("Book") == cached
    assert await source.search("BOOK", cached_only=True) == cached
    assert cached.groups[0].editions[0][1] == "Annual"
    assert fetch.await_count == 120


def detail_html():
    return """
    <link rel="canonical" href="https://leagueofcomicgeeks.com/comic/321/book-1">
    <div class="series-meta"><a href="/comics/series/42/book">Book</a></div>
    <h1>Book #1</h1><div class="release-date">Mar 11th, 2026</div>
    <div class="font-italic">Comic &middot; 28 pages &middot; $4.99 &middot; Card Stock</div>"""


@pytest.mark.parametrize(
    "before,after,linked,reason",
    [
        ("<h1>", "<h1>private #2</h1><h1>", False, "conflicting_heading"),
        ("<h1>Book #1</h1>", "", False, "heading_count"),
        ("/comic/321/", "/comic/322/", False, "issue_address"),
        ("book-1", "book-1?token=private", False, "issue_address"),
        ("book-1", "private", True, "linked_address"),
        ("series-meta", "related", False, "missing_parent_evidence"),
        ("/series/42/", "/series/77/", False, "parent_address"),
        ("Book #1", "Book #1 private", False, "catalog_heading"),
        ("Book #1", "private #1", True, "linked_heading"),
        ('rel="canonical"', 'rel="alternate"', True, "missing_issue_evidence"),
    ],
)
def test_detail_rejection_diagnostics_are_structural_only(
    monkeypatch, before, after, linked, reason
):
    pytest.importorskip("selectolax.parser")
    from pullbox.providers.metadata import locg_reader
    from pullbox.providers.metadata.locg import LinkedPublication, Publication

    log = Mock()
    monkeypatch.setattr(locg_reader, "logger", log)
    row = (
        LinkedPublication(id=321, title="private library #1", slug="book-1", expected_number="1")
        if linked
        else Publication(id=321, title="Book #1", slug="book-1")
    )
    markup = detail_html().replace(before, after) + "<p>private</p>"
    assert locg_reader._parse_detail(markup.encode(), 42, row) is None
    log.warning.assert_called_once()
    assert log.warning.call_args.args == ("locg_issue_detail_rejected",)
    facts = log.warning.call_args.kwargs
    assert (facts["reason"], facts["locg_series_id"], facts["locg_issue_id"]) == (reason, 42, 321)
    assert "private" not in str(facts) and "Book" not in str(facts) and "https:" not in str(facts)
    if reason == "parent_address":
        assert facts["parent_ids"] == [77]
    if reason == "missing_parent_evidence":
        assert facts["other_parent_links"] == 1
    if reason == "catalog_heading":
        assert facts["heading_starts_with_title"]


@pytest.mark.parametrize(
    "other", ["<h1>Book #1</h1>", "<h1>private announcement</h1>", "<h1></h1>"]
)
@pytest.mark.parametrize("first", [True, False])
def test_detail_requires_corroborated_issue_among_multiple_headings(monkeypatch, other, first):
    pytest.importorskip("selectolax.parser")
    from pullbox.providers.metadata import locg_reader
    from pullbox.providers.metadata.locg import Publication

    log = Mock()
    monkeypatch.setattr(locg_reader, "logger", log)
    row = Publication(id=321, title="Book #1", slug="book-1")
    main = "<h1>Book #1</h1>"
    markup = detail_html().replace(main, other + main if first else main + other)
    markup = markup.replace(
        '<div class="series-meta"><a href="/comics/series/42/book">Book</a></div>',
        '<meta property="og:url" content="/comic/321/book-1">'
        '<div class="comic-cover-view"><div class="series-pagination">'
        '<a class="series" href="/comics/series/42/book">Series</a></div></div>',
    )
    detail = locg_reader._parse_detail(markup.encode(), 42, row)
    assert detail is not None and (detail.page_count, detail.price) == (28, "$4.99")
    assert detail.parent_slug == "book"
    log.warning.assert_not_called()
    log.info.assert_called_once()
    assert log.info.call_args.args == ("locg_issue_detail_verified",)
    facts = log.info.call_args.kwargs
    assert facts["matching_headings"] == (2 if main == other else 1)
    assert facts["parent_ids"] == [42] and facts["issue_ids"] == [321]
    assert "page_count" in facts["fields"]
    assert all(value not in str(facts) for value in ("private", "Book", "https:", "$4.99"))


@pytest.mark.parametrize(
    "before,after",
    [
        ("Book #1", "Other #1"),
        ("<h1>", "<h1>Book #2</h1><h1>"),
        ("<h1>", "<h1>Book #1A</h1><h1>"),
        ("<h1>", "<h1>Book #1 second printing</h1><h1>"),
        ("<h1>", "<h1>Variant Cover</h1><h1>"),
        ("<h1>", "<h1>Other Issue 2</h1><h1>"),
        ('rel="canonical"', 'rel="alternate"'),
        ("<h1>", '<meta property="og:url" content="/comic/322/book-2"><h1>'),
        ("/comic/321/", "/comic/322/"),
        ("series-meta", "related"),
        ("/series/42/", "/series/43/"),
        ("<h1>Book #1</h1>", '<div class="variants"><h1>Book #1</h1></div>'),
    ],
)
def test_multiple_headings_do_not_override_identity_or_edition_evidence(before, after):
    pytest.importorskip("selectolax.parser")
    from pullbox.providers.metadata.locg import Publication
    from pullbox.providers.metadata.locg_reader import _parse_detail

    markup = detail_html().replace(before, after) + "<h1>Announcement</h1>"
    row = Publication(id=321, title="Book #1", slug="book-1")
    assert _parse_detail(markup.encode(), 42, row) is None


@pytest.mark.parametrize(
    "container",
    [
        'class="listing-description"',
        'class="review-content"',
        'class="review-body"',
        'class="comment-body"',
        'class="dashboard-feed user-review-feed discussion-feed"',
        'class="dashboard-feed user-review-feed" id="discussion-feed"',
    ],
)
def test_content_headings_are_never_identity_evidence(container, monkeypatch):
    pytest.importorskip("selectolax.parser")
    from pullbox.providers.metadata import locg_reader
    from pullbox.providers.metadata.locg import Publication

    row = Publication(id=321, title="Book #1", slug="book-1")
    log = Mock()
    monkeypatch.setattr(locg_reader, "logger", log)
    content = f"<div {container}><div><h1>private review of Book #2</h1></div></div>"
    markup = content + detail_html()
    assert locg_reader._parse_detail(markup.encode(), 42, row) is not None
    assert log.info.call_args.kwargs["content_headings"] == 1
    assert "private review" not in str(log.info.call_args)
    for bad in (
        markup.replace("Book #1", "Book #3").replace("private review of Book #2", "Book #1"),
        markup.replace("/comic/321/", "/comic/322/"),
        markup.replace("/series/42/", "/series/77/"),
        markup + "<h1>Book #1B</h1>",
    ):
        assert locg_reader._parse_detail(bad.encode(), 42, row) is None


def test_variant_heading_diagnostics_survive_removing_alternate_editions(monkeypatch):
    pytest.importorskip("selectolax.parser")
    from pullbox.providers.metadata import locg_reader
    from pullbox.providers.metadata.locg import Publication

    row = Publication(id=321, title="Book #1", slug="book-1")
    log = Mock()
    monkeypatch.setattr(locg_reader, "logger", log)
    variants = (
        '<div class="variants"><h1>private Cover B #2</h1>'
        '<div class="release-date">Apr 22nd, 2026</div>'
        '<div class="font-italic">Comic &middot; 64 pages &middot; $9.99</div></div>'
        '<div class="variants"><h1>Book #1 second printing</h1></div>'
    )
    markup = variants + detail_html()
    detail = locg_reader._parse_detail(markup.encode(), 42, row)
    assert detail is not None
    assert (detail.page_count, detail.price, detail.release_date) == (28, "$4.99", "2026-03-11")
    facts = log.info.call_args.kwargs
    assert (facts["headings"], facts["variant_headings"], facts["matching_headings"]) == (3, 2, 1)
    assert facts["conflicting_headings"] == 0
    assert "private" not in str(log.info.call_args)
    assert locg_reader._parse_detail((markup + "<h1>Book #2</h1>").encode(), 42, row) is None
    assert log.warning.call_args.kwargs["reason"] == "conflicting_heading"


def test_linked_multi_heading_requires_exact_address_and_verified_title():
    pytest.importorskip("selectolax.parser")
    from pullbox.providers.metadata.locg import LinkedPublication
    from pullbox.providers.metadata.locg_reader import _parse_detail

    row = LinkedPublication(id=321, title="Custom #1", slug="book-1", expected_number="1")
    markup = detail_html() + "<h1>Announcement</h1>"
    assert _parse_detail(markup.encode(), 42, row) is not None
    for invalid in (
        markup.replace("book-1", "wrong-slug"),
        markup.replace("Book #1", "Book #2"),
        markup.replace(">Book</a>", ">Other</a>"),
        markup.replace("Announcement", "Custom #1"),
    ):
        assert _parse_detail(invalid.encode(), 42, row) is None


def test_detail_navigation_diagnostics_do_not_relax_verification(monkeypatch):
    pytest.importorskip("selectolax.parser")
    from pullbox.providers.metadata import locg_reader
    from pullbox.providers.metadata.locg import Publication

    log = Mock()
    monkeypatch.setattr(locg_reader, "logger", log)
    row = Publication(id=321, title="Book #1", slug="book-1")
    assert locg_reader._parse_detail(detail_html().encode(), 42, row) is not None
    log.warning.assert_not_called()
    nav = '<a class="series" href="/comics/series/42/book">Series</a>'
    markup = detail_html() + (
        f'<div class="comic-cover-view"><div class="series-pagination">{nav}{nav}</div></div>'
    )
    assert locg_reader._parse_detail(markup.encode(), 42, row) is None
    facts = log.warning.call_args.kwargs
    assert facts["reason"] == "multiple_navigators" and facts["navigators"] == 2
    assert facts["parent_ids"] == [42]


def test_detail_reads_only_explicit_character_cards_for_enrichment():
    pytest.importorskip("selectolax.parser")
    from pullbox.providers.metadata.locg import Publication
    from pullbox.providers.metadata.locg_reader import _parse_detail

    row = Publication(id=321, title="Book #1", slug="book-1")
    markup = (
        detail_html()
        + """
        <section id="characters-1">
          <div class="col-auto"><div class="name"><a href="/character/1/jo">Jo</a></div>
            <div class="real-name">Not a separate character</div>
            <div class="universe">Earth-01</div></div>
          <div class="col-auto"><div class="name"><a href="/character/2/sam">Sam</a></div>
            <div class="universe">Earth-01</div></div>
        </section>
        <div class="name"><a href="/character/4/other">Other</a></div>"""
    )
    detail = _parse_detail(markup.encode(), 42, row)
    assert detail.characters == ("Jo", "Sam")
    assert [entry.name for entry in detail.universes] == ["Earth-01"]
    for invalid in (markup.replace("/character/1/", "/people/1/"), markup.replace(">Sam<", ">Jo<")):
        detail = _parse_detail(invalid.encode(), 42, row)
        assert not detail.characters and not detail.universes and detail.page_count == 28


async def test_series_profile_uses_one_paced_verified_page(transport, proxy, monkeypatch):
    factory, get = transport
    wait = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", wait)
    reader = LocgPreviewReader()
    assert await reader.series_details(42, "../other") is None
    get.assert_not_awaited()
    get.side_effect = response(titles())
    await reader.series("Book")

    async def detail(url, content_callback, **kwargs):
        assert url == "https://leagueofcomicgeeks.com/comics/series/42/book"
        content_callback(
            (
                f'<link rel="canonical" href="{url}"><div class="page-details">'
                '<h1>Book</h1><div class="header-intro"><a>Pub</a> &middot; 2026</div></div>'
            ).encode()
        )
        return SimpleNamespace(status_code=200, headers={})

    get.side_effect = detail
    hit = await reader.series_details(42, "book")
    assert (hit.title, hit.year) == ("Book", 2026)
    assert get.await_count == 2
    assert 29 < wait.await_args.args[0] <= 30
    factory.assert_called_once()


async def test_detail_reuses_catalog_identity_and_pacing(transport, proxy, monkeypatch):
    from selectolax.parser import HTMLParser

    from pullbox.providers.metadata.locg_reader import _publication

    factory, get = transport
    wait = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", wait)
    reader = LocgPreviewReader()
    get.side_effect = response(titles())
    await reader.series("Book")
    row = _publication(
        HTMLParser(
            '<li data-comic="321"><div class="title">'
            '<a href="/comic/321/book-1">Book #1</a></div></li>'
        ).css_first("li")
    )

    async def detail(url, content_callback, **kwargs):
        assert url == "https://leagueofcomicgeeks.com/comic/321/book-1"
        content_callback(detail_html().encode())
        return SimpleNamespace(status_code=200, headers={"content-type": "text/html"})

    get.side_effect = detail
    info = await reader.issue_details(42, row)
    assert (info.page_count, info.release_date, info.price) == (28, "2026-03-11", "$4.99")
    assert get.await_count == 2
    assert 29 < wait.await_args.args[0] <= 30
    factory.assert_called_once()
    assert factory.call_args.kwargs["proxy_auth"] == proxy.auth
    assert not factory.call_args.kwargs["allow_redirects"]
    assert not factory.call_args.kwargs["retry"]


@pytest.mark.parametrize(
    "before,after",
    [
        ("/comic/321/", "/comic/322/"),
        ("/comic/321/book-1", "/comic/321/book-1?variant=322"),
        ("/comics/series/42/", "/comics/series/77/"),
        ("Book #1", "Book #1A"),
        ("https://leagueofcomicgeeks.com", "https://elsewhere.test"),
    ],
)
def test_detail_rejects_another_edition_or_parent(before, after):
    pytest.importorskip("selectolax.parser")
    from pullbox.providers.metadata.locg import Publication
    from pullbox.providers.metadata.locg_reader import _parse_detail

    row = Publication(id=321, title="Book #1", slug="book-1")
    assert _parse_detail(detail_html().replace(before, after).encode(), 42, row) is None


@pytest.mark.parametrize(
    ("reason", "status"),
    [
        ("response_too_large", None),
        ("transport_error", None),
        ("parse_error", 200),
        ("validation_error", 200),
    ],
)
async def test_detail_failure_diagnostics_are_bounded_and_private(
    transport, monkeypatch, reason, status
):
    from pullbox.providers.metadata import locg_reader
    from pullbox.providers.metadata.locg import CatalogPreviewError, IssueDetails, Publication

    _, get = transport
    reader = LocgPreviewReader()
    row = Publication(id=321, title="Private title", slug="private-slug")
    log = Mock()
    monkeypatch.setattr(locg_reader, "logger", log)
    body = b"<html>private payload</html>"
    limit = 5 * 1024 * 1024

    async def send(*args, content_callback, **kwargs):
        if reason == "response_too_large":
            content_callback(b"x" * limit)
            try:
                content_callback(body)
            except ValueError:
                # A transport may replace the callback error with its own.
                raise RuntimeError("private callback message") from None
        content_callback(body)
        if reason == "transport_error":
            raise RuntimeError("private transport message")
        return SimpleNamespace(status_code=200)

    def parse(*args):
        if reason == "validation_error":
            return IssueDetails.model_validate({"page_count": "private input"})
        raise ValueError("private parse message")

    get.side_effect = send
    monkeypatch.setattr(locg_reader, "_parse_detail", parse)
    with pytest.raises(CatalogPreviewError) as exc:
        await reader.issue_details(42, row)
    log.warning.assert_called_once()
    assert log.warning.call_args.args == ("locg_issue_detail_failed",)
    fields = log.warning.call_args.kwargs
    assert fields["locg_series_id"] == 42 and fields["locg_issue_id"] == 321
    assert fields["reason"] == reason and fields["http_status"] == status
    assert fields["byte_limit"] == limit
    assert fields["observed_bytes"] == len(body) + (limit if reason == "response_too_large" else 0)
    if reason == "validation_error":
        assert fields["validation_field"] == "page_count"
        assert fields["validation_code"] == "int_parsing"
    assert "private" not in (str(log.mock_calls) + str(exc.value)).lower()
    if reason == "response_too_large":
        assert "5 MiB" in str(exc.value)
        assert get.await_count == 1
        return
    with pytest.raises(CatalogPreviewError):
        await reader.issue_details(42, row)
    get.assert_awaited_once()


@pytest.mark.parametrize("operation", ["Search", "Issue counts", "Editions", "Catalog"])
@pytest.mark.parametrize("callback", ["direct", "wrapped", "suppressed"])
async def test_list_byte_limit_stops_only_one_lookup(transport, monkeypatch, operation, callback):
    from pullbox.providers.metadata import locg_reader
    from pullbox.providers.metadata.locg import LocgResponseLimitError

    _, get = transport
    received = []
    log, wait = Mock(), AsyncMock()
    monkeypatch.setattr(locg_reader, "logger", log)
    monkeypatch.setattr(asyncio, "sleep", wait)
    limit = 2 * 1024 * 1024

    async def send(*args, content_callback, **kwargs):
        received.append(content_callback(b"x" * limit))
        try:
            received.append(content_callback(b"x"))
        except ValueError:
            if callback == "direct":
                raise
            if callback == "wrapped":
                raise RuntimeError("private URL") from None
        return SimpleNamespace(status_code=200)

    get.side_effect = send
    reader = LocgPreviewReader(clock=lambda: 1)
    with pytest.raises(LocgResponseLimitError, match="2 MiB") as error:
        if operation == "Search":
            await reader.series("private")
        elif operation == "Issue counts":
            await reader.standard_series("private")
        elif operation == "Editions":
            await reader.publications("", 42)
        else:
            await reader.catalog(42, 0)
    assert received == [limit]
    get.assert_awaited_once()
    log.warning.assert_called_once()
    fields = log.warning.call_args.kwargs
    assert fields["operation"] == operation and fields["byte_limit"] == limit
    assert fields["observed_bytes"] == limit + 1
    assert fields["http_status"] == (200 if callback == "suppressed" else None)
    assert "private" not in str(error.value) + str(log.mock_calls)
    get.side_effect = response(titles())
    assert (await reader.series("Book")).items[0].id == 42
    wait.assert_awaited_once_with(20)


@pytest.mark.parametrize("status", [403, 429])
async def test_explicit_denial_takes_priority_over_callback_overflow(transport, status):
    from pullbox.providers.metadata.locg import LocgDeniedError, LocgPausedError

    async def send(*args, content_callback, **kwargs):
        with pytest.raises(ValueError):
            content_callback(b"x" * (2 * 1024 * 1024 + 1))
        return SimpleNamespace(status_code=status, headers={})

    _, get = transport
    get.side_effect = send
    reader = LocgPreviewReader()
    expected = LocgDeniedError if status == 403 else LocgPausedError
    with pytest.raises(expected):
        await reader.series("Book")
    with pytest.raises(expected):
        await reader.series("Other")
    get.assert_awaited_once()


@pytest.mark.parametrize("operation", ["Search", "Catalog", "Editions"])
async def test_long_publication_title_is_a_local_limit(transport, monkeypatch, operation):
    from pullbox.providers.metadata import locg_reader
    from pullbox.providers.metadata.locg import LocgResponseLimitError

    _, get = transport
    log = Mock()
    monkeypatch.setattr(locg_reader, "logger", log)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    data = titles() if operation == "Search" else editions()
    data["list"] = data["list"].replace(">Book", ">private" + "x" * 512)
    if operation == "Catalog":
        data["configurator"].update(list="series", extendable=0, result_count=3)
    get.side_effect = response(data)
    reader = LocgPreviewReader()
    with pytest.raises(LocgResponseLimitError, match="title") as error:
        if operation == "Search":
            await reader.series("Book")
        elif operation == "Editions":
            await reader.publications("", 42)
        else:
            await reader.catalog(42, 0)
    assert "private" not in str(error.value) + str(log.mock_calls)
    assert log.warning.call_args.kwargs["operation"] == operation
    get.side_effect = response(titles())
    assert (await reader.series("Other")).items[0].id == 42


async def test_oversized_catalog_keeps_the_reason_on_repeated_issue_lookups(transport, monkeypatch):
    from pullbox.providers.metadata.locg import LocgResponseLimitError, SeriesHit

    _, get = transport
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    discovery = LocgDiscovery(LocgPreviewReader())
    parent = SeriesHit(id=42, title="Book")
    get.side_effect = response({"extra": "x" * (2 * 1024 * 1024)})
    for number in ("1", "2"):
        with pytest.raises(LocgResponseLimitError, match="2 MiB"):
            await discovery.editor_issue(parent, number, number, "binding")
    get.assert_awaited_once()
    get.side_effect = response(titles())
    assert (await discovery.search("Book", series_only=True)).groups
    assert get.await_count == 2


@pytest.mark.parametrize("malformed", [True, False])
async def test_only_size_errors_are_isolated_in_issue_validation(transport, monkeypatch, malformed):
    from pullbox.providers.metadata import locg_reader
    from pullbox.providers.metadata.locg import (
        CatalogPreviewError,
        IssueDetails,
        LocgResponseLimitError,
        Publication,
    )

    def parse(*args):
        return IssueDetails.model_validate(
            {"description": "private" * 3000, "page_count": "private" if malformed else 1}
        )

    _, get = transport
    get.side_effect = response(titles())
    log = Mock()
    monkeypatch.setattr(locg_reader, "logger", log)
    monkeypatch.setattr(locg_reader, "_parse_detail", parse)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    reader = LocgPreviewReader()
    row = Publication(id=321, title="Book #1", slug="book-1")
    with pytest.raises(CatalogPreviewError) as error:
        await reader.issue_details(42, row)
    assert "private" not in str(log.mock_calls) + str(error.value)
    if malformed:
        assert not isinstance(error.value, LocgResponseLimitError)
        with pytest.raises(CatalogPreviewError, match="stopped"):
            await reader.series("Other")
        get.assert_awaited_once()
    else:
        assert isinstance(error.value, LocgResponseLimitError)
        assert (await reader.series("Other")).items[0].id == 42


@pytest.mark.parametrize("status", [403, 429, 503])
async def test_detail_denial_stops_the_shared_reader(transport, status):
    from pullbox.providers.metadata.locg import CatalogPreviewError, LocgPausedError, Publication

    _, get = transport
    reader = LocgPreviewReader()
    get.side_effect = response({}, status)
    row = Publication(id=321, title="Book #1", slug="book-1")
    with pytest.raises((CatalogPreviewError, LocgPausedError)):
        await reader.issue_details(42, row)
    with pytest.raises((CatalogPreviewError, LocgPausedError)):
        await reader.series("Another title")
    get.assert_awaited_once()


async def test_untrusted_or_variant_slug_never_fetched(transport):
    from selectolax.parser import HTMLParser

    from pullbox.providers.metadata.locg_reader import _publication

    _, get = transport
    reader = LocgPreviewReader()
    for url in ("/comic/321/..", "/comic/321/b%2Fook", "/comic/321/book?variant=322"):
        key = 322 if "variant" in url else 321
        row = _publication(
            HTMLParser(
                f'<li data-comic="{key}"><div class="title"><a href="{url}">Book #1</a></div></li>'
            ).css_first("li")
        )
        assert await reader.issue_details(42, row) is None
    get.assert_not_awaited()


def test_direct_address_with_custom_library_title_requires_provider_identity():
    pytest.importorskip("selectolax.parser")
    from pullbox.providers.metadata.locg import SeriesHit
    from pullbox.providers.metadata.locg_reader import _parse_detail
    from pullbox.services.locg_addresses import linked_address

    hit = linked_address(
        "https://leagueofcomicgeeks.com/comic/321/book-1",
        SeriesHit(id=42, title="My custom title"),
        "1",
        "321",
    )
    assert hit is not None
    markup = detail_html()
    assert _parse_detail(markup.encode(), 42, hit).page_count == 28
    for bad in (
        markup.replace("Book #1", "Other #1"),
        markup.replace("Book #1", "Book #1A"),
        markup.replace("Book #1", "Book #1 2nd Printing"),
        markup.replace("/42/", "/77/"),
        markup.replace("/321/", "/322/"),
        markup.replace("book-1", "book-1?variant=322"),
        markup.replace("book-1", "another"),
        markup.replace('rel="canonical"', 'rel="alternate"'),
        markup.replace(">Book</a>", ">Unrelated</a>"),
    ):
        assert _parse_detail(bad.encode(), 42, hit) is None


def test_issue_detail_verifies_cover_navigation_without_using_related_or_submission_links():
    pytest.importorskip("selectolax.parser")
    from pullbox.providers.metadata.locg import SeriesHit
    from pullbox.providers.metadata.locg_reader import _parse_detail
    from pullbox.services.locg_addresses import linked_address

    url = "https://leagueofcomicgeeks.com/comic/1730586/barbara-gordon-breakout-8"
    series = "/comics/series/198526/barbara-gordon-breakout"
    hit = linked_address(
        url, SeriesHit(id=198526, title="Barbara Gordon: Breakout"), "8", "1730586"
    )
    assert hit is not None
    navigation = f'<a class="btn btn-navigational series flex-fill" href="{series}">Series</a>'
    markup = f"""
    <link rel="canonical" href="{url}">
    <meta property="og:url" content="{url}">
    <h1>Barbara Gordon: Breakout #8</h1>
    <a href="{series}/submit-new-issue?variant=1">Submit New Variant Cover</a>
    <div class="comic-cover-view"><div class="series-pagination btn-group">
      {navigation}
    </div></div>
    <div class="related"><a href="{series}">Related</a></div>
    <div class="font-italic">Comic &middot; 32 pages &middot; $3.99</div>
    <div class="details-addtl-block"><span class="name">UPC</span>
      <span class="value">123456789012</span></div>"""
    detail = _parse_detail(markup.encode(), 198526, hit)
    assert detail is not None
    assert (detail.page_count, detail.price, detail.upc) == (32, "$3.99", "123456789012")
    wrong = navigation.replace("/198526/", "/99/")
    for invalid in (
        markup.replace(navigation, ""),
        markup.replace("comic-cover-view", "related"),
        markup.replace(navigation, wrong),
        markup.replace(navigation, navigation + wrong),
        markup.replace(navigation, navigation.replace(series, series + "/submit-new-issue")),
        markup.replace(navigation, navigation.replace(series, "https://elsewhere.test" + series)),
        markup.replace('rel="canonical"', 'rel="other"').replace('property="og:url"', ""),
        markup.replace(f'content="{url}"', f'content="{url}?variant=2262552"'),
        markup.replace("Breakout #8", "Breakout #8A"),
        markup.replace("Barbara Gordon: Breakout #8", "Series #8"),
        markup + '<div class="series-meta"><a href="/comics/series/99/book">Other</a></div>',
    ):
        assert _parse_detail(invalid.encode(), 198526, hit) is None
