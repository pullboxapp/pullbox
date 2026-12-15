"""Shared, bounded decoding and short-lived storage for search cover images."""

import asyncio
import io
from collections.abc import Awaitable, Callable
from time import monotonic

import httpx
from PIL import Image

_MAX_BYTES = 2 * 1024 * 1024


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


async def read_thumbnail(response: httpx.Response, *, allow_jpg: bool = False) -> bytes | None:
    """Require an unencoded, bounded JPEG and return only re-encoded pixels."""
    content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
    if (
        response.status_code != 200
        or not (content_type == "image/jpeg" or (allow_jpg and content_type == "image/jpg"))
        or response.headers.get("content-encoding", "identity").lower() != "identity"
    ):
        return None
    length = response.headers.get("content-length")
    if length is not None and not (
        length.isascii() and length.isdecimal() and len(length) <= 8 and int(length) <= _MAX_BYTES
    ):
        return None
    data = bytearray()
    async for chunk in response.aiter_raw():
        if len(data) + len(chunk) > _MAX_BYTES:
            return None
        data.extend(chunk)
    return await asyncio.to_thread(_thumbnail, data)


type CacheKey = tuple[str, int, str]


class ThumbnailCache:
    """Cache only derived pixels. Visible rows in different tabs can share an in-flight read."""

    def __init__(self) -> None:
        self.entries: dict[CacheKey, tuple[float, bytes]] = {}
        self.pending: dict[CacheKey, asyncio.Future[bytes | None]] = {}

    def peek(self, key: CacheKey) -> bytes | None:
        """A confirmed add may reuse pixels but must not start or wait for a fetch."""
        hit = self.entries.get(key)
        return hit[1] if hit is not None and hit[0] > monotonic() else None

    async def get(self, key: CacheKey, load: Callable[[], Awaitable[bytes | None]]) -> bytes | None:
        if (cached := self.peek(key)) is not None:
            return cached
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
