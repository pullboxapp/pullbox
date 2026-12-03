"""Only GCD-issued cover tickets can yield a short-lived display thumbnail."""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr

from pullbox.providers.metadata import gcd_thumbnail as thumbnail

TICKET = "https://files1.comics.org/img/gcd/covers_by_id/100/w400/100001.jpg?verify=123-a%2Fb%3D"


@pytest.mark.parametrize(
    "invalid",
    [
        TICKET.replace("files1.comics.org", "files1.comics.org.example.test"),
        TICKET.replace("files1.comics.org", "name@files1.comics.org"),
        TICKET.replace("/w400/", "/../w400/"),
        TICKET.replace("https:", "http:"),
        TICKET + "&other=1",
        TICKET + "#x",
        TICKET.replace("verify=", "other="),
        TICKET + "\n",
        TICKET + "%xx",
    ],
)
async def test_unapproved_ticket_never_constructs_a_transport(monkeypatch, invalid):
    monkeypatch.setattr(
        thumbnail, "cover_transport", lambda: pytest.fail("Unexpected media request")
    )
    assert await thumbnail.fetch_thumbnail(SecretStr(invalid)) is None


@pytest.mark.parametrize(
    "status,headers,body",
    [
        (302, {"Location": TICKET}, b""),
        (403, {}, b"expired"),
        (200, {"Content-Type": "text/html"}, b"<html>"),
        (200, {"Content-Type": "image/jpeg"}, b"not a JPEG"),
        (200, {"Content-Type": "image/jpeg", "Content-Encoding": "gzip"}, b""),
        (200, {"Content-Type": "image/jpeg", "Content-Length": "2097153"}, b""),
        (200, {"Content-Type": "image/jpeg"}, b"a" * (2 * 1024 * 1024 + 1)),
    ],
    ids=["redirect", "expired", "html", "invalid-jpeg", "encoded", "length", "stream-limit"],
)
async def test_failed_media_is_not_followed_or_returned(monkeypatch, status, headers, body):
    calls = []

    def media(req):
        calls.append(req)
        return httpx.Response(status, headers=headers, stream=httpx.ByteStream(body))

    monkeypatch.setattr(thumbnail, "cover_transport", lambda: httpx.MockTransport(media))
    assert await thumbnail.fetch_thumbnail(SecretStr(TICKET)) is None
    assert len(calls) == 1


async def test_simultaneous_rows_share_pixels_within_the_same_revision_only():
    cache = thumbnail.ThumbnailCache()
    ready, unblock = asyncio.Event(), asyncio.Event()

    async def load():
        ready.set()
        await unblock.wait()
        return b"thumbnail"

    key = ("account", 1, "123")
    first = asyncio.create_task(cache.get(key, load))
    await ready.wait()
    no_read = AsyncMock()
    second = asyncio.create_task(cache.get(key, no_read))
    unblock.set()
    assert await first == await second == b"thumbnail"
    assert await cache.get(key, no_read) == b"thumbnail"
    no_read.assert_not_called()
    fresh = AsyncMock(return_value=None)
    assert await cache.get(("account", 2, "123"), fresh) is None
    fresh.assert_awaited_once()
