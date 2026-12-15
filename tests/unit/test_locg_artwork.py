"""LOCG cover reuse is limited to a previously displayed, verified image."""

import io
from unittest.mock import AsyncMock

import httpx
from PIL import Image

from pullbox.core import metadata_proxy
from pullbox.providers.metadata import search_thumbnail
from pullbox.providers.metadata.locg import (
    CatalogPage,
    LocgDiscovery,
    Publication,
    PublicationPage,
    SeriesHit,
    SeriesPage,
)
from pullbox.providers.metadata.locg_reader import LocgPreviewReader


async def test_reuse_only_the_selected_cards_cached_pixels(monkeypatch):
    reader = LocgPreviewReader()
    discovery = LocgDiscovery(reader)
    now = 0
    monkeypatch.setattr(search_thumbnail, "monotonic", lambda: now)
    monkeypatch.setattr(
        metadata_proxy,
        "_active",
        metadata_proxy.ProxySettings(enabled=True, host="proxy.test", metron=True),
    )
    requests = []

    def media(request):
        requests.append(request.url.path)
        color = "red" if request.url.path.endswith("-222.jpg") else "blue"
        data = io.BytesIO()
        Image.new("RGB", (80, 120), color=color).save(data, "JPEG")
        return httpx.Response(
            200, stream=httpx.ByteStream(data.getvalue()), headers={"Content-Type": "image/jpeg"}
        )

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kw: httpx.MockTransport(media))
    parent = SeriesHit(id=11, title="Book", cover_id=111)
    annual = Publication(id=222, title="Book Annual #1", cover_id=222)
    trade = Publication(id=333, title="Book Vol. 1 TP")
    reader.series = AsyncMock(return_value=SeriesPage(items=(parent,), total=1))
    reader.publications = AsyncMock(
        return_value=PublicationPage(series_id=11, items=(annual, trade), total=2)
    )
    reader.catalog = AsyncMock(
        return_value=CatalogPage(
            series_id=11, offset=0, items=(Publication(id=111, title="Book #1"),), total=1
        )
    )
    await discovery.search("Book")
    await discovery.catalog("Book", 11, 1)
    series = discovery.selection("Book", 11)
    edition = discovery.selection("Book", 11, 222)
    no_art = discovery.selection("Book", 11, 333)
    assert discovery.cached_cover(series) is None
    assert not requests
    blue = await discovery.thumbnail(111)
    assert blue and discovery.cached_cover(series) == blue
    assert discovery.cached_cover(edition) is None
    red = await discovery.thumbnail(222)
    assert red and red != blue and discovery.cached_cover(edition) == red
    assert discovery.cached_cover(no_art) is None
    now += 181
    assert discovery.cached_cover(series) is None
    assert discovery.cached_cover(edition) is None
    assert len(requests) == 2
