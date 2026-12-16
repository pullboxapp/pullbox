"""Ephemeral, server-side thumbnails for GCD API search results."""

import asyncio
import re

import httpx
from pydantic import SecretStr

from pullbox import __version__
from pullbox.core.metadata_proxy import MetadataTransport
from pullbox.providers.metadata.search_thumbnail import ThumbnailCache as ThumbnailCache
from pullbox.providers.metadata.search_thumbnail import read_thumbnail

_TICKET = re.compile(
    r"https://files1\.comics\.org/img/gcd/covers_by_id/[0-9]{1,12}/w400/[0-9]{1,12}\.jpg"
    r"\?verify=(?:[A-Za-z0-9_.~+/=-]|%[0-9A-Fa-f]{2}){1,512}"
)


def cover_ticket(value: object) -> SecretStr | None:
    if isinstance(value, str) and len(value) <= 2048 and _TICKET.fullmatch(value):
        return SecretStr(value)
    return None


def cover_transport() -> httpx.AsyncBaseTransport:
    return MetadataTransport(trust_env=False)


async def fetch_thumbnail(ticket: SecretStr, *, full: bool = False) -> bytes | None:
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
                return await read_thumbnail(response, full=full)
            finally:
                await response.aclose()
    except (TimeoutError, httpx.HTTPError):
        return None
