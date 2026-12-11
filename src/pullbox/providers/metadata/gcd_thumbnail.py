"""Ephemeral, server-side thumbnails for GCD API search results."""

import asyncio
import io
import re
from collections.abc import Awaitable, Callable
from time import monotonic

import httpx
from PIL import Image
from pydantic import SecretStr

from pullbox import __version__
from pullbox.core.metadata_proxy import MetadataTransport

_TICKET = re.compile(
    r"https://files1\.comics\.org/img/gcd/covers_by_id/[0-9]{1,12}/w400/[0-9]{1,12}\.jpg"
    r"\?verify=(?:[A-Za-z0-9_.~+/=-]|%[0-9A-Fa-f]{2}){1,512}"
)
_MAX_BYTES = 2 * 1024 * 1024


def cover_ticket(value: object) -> SecretStr | None:
    if isinstance(value, str) and len(value) <= 2048 and _TICKET.fullmatch(value):
        return SecretStr(value)
    return None


def cover_transport() -> httpx.AsyncBaseTransport:
    return MetadataTransport(trust_env=False)


def _thumbnail(data: bytearray) -> bytes | None:
    try:
        with Image.open(io.BytesIO(data), formats=("JPEG",)) as cover:
            if cover.width > 400 or cover.height > 2000:
                return None
            cover.thumbnail((160, 240))
            with cover.convert("RGB") as pixels:
                pixels.info.clear()
                output = io.BytesIO()
                pixels.save(output, format="JPEG", quality=80)
                return output.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


async def fetch_thumbnail(ticket: SecretStr) -> bytes | None:
    url = ticket.get_secret_value()
    if not cover_ticket(url):
        return None
    # No API credentials, cookies, redirects or HTTP client URL logging.
    req = httpx.Request(
        "GET",
        url,
        headers={
            "Accept": "image/jpeg",
            "Accept-Encoding": "identity",
            "User-Agent": f"Pullbox/{__version__}",
        },
        extensions={"timeout": httpx.Timeout(4).as_dict()},
    )
    try:
        async with asyncio.timeout(5), cover_transport() as transport:
            response = await transport.handle_async_request(req)
            try:
                if (
                    response.status_code != 200
                    or response.headers.get("content-type", "").split(";")[0].strip().lower()
                    != "image/jpeg"
                    or response.headers.get("content-encoding", "identity").lower() != "identity"
                ):
                    return None
                length = response.headers.get("content-length")
                if length is not None and not (
                    length.isascii()
                    and length.isdecimal()
                    and len(length) <= 8
                    and int(length) <= _MAX_BYTES
                ):
                    return None
                data = bytearray()
                async for chunk in response.aiter_raw():
                    if len(data) + len(chunk) > _MAX_BYTES:
                        return None
                    data.extend(chunk)
            finally:
                await response.aclose()
            return await asyncio.to_thread(_thumbnail, data)
    except (TimeoutError, httpx.HTTPError):
        return None


type CacheKey = tuple[str, int, str]


class ThumbnailCache:
    """Cache only derived pixels. Visible rows in different tabs can share an in-flight read."""

    def __init__(self) -> None:
        self.entries: dict[CacheKey, tuple[float, bytes]] = {}
        self.pending: dict[CacheKey, asyncio.Future[bytes | None]] = {}

    async def get(self, key: CacheKey, load: Callable[[], Awaitable[bytes | None]]) -> bytes | None:
        hit = self.entries.get(key)
        if hit is not None and hit[0] > monotonic():
            return hit[1]
        if key in self.pending:
            return await asyncio.shield(self.pending[key])
        if len(self.pending) >= 2:
            return None
        future = self.pending[key] = asyncio.get_running_loop().create_future()
        pixels = None
        try:
            pixels = await load()
            if pixels is not None:
                self.entries.pop(key, None)
                if len(self.entries) >= 64:
                    del self.entries[next(iter(self.entries))]
                self.entries[key] = (monotonic() + 180, pixels)
            return pixels
        finally:
            future.set_result(pixels)
            self.pending.pop(key)
