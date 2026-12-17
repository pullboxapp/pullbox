"""LOCG lookups through TRAWL's API in one named session, leaving through a proxy.

The reader treats this like its curl session: ``get`` returns a status code and feeds the
body to ``content_callback``. TRAWL's browser keeps the Cloudflare clearance inside the
named session, so only the first request (or one after TRAWL restarts) solves a challenge.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import httpx
import structlog

from pullbox.providers.metadata.locg import LocgProxyError
from pullbox.services.locg_forwarder import LocgForwarder

if TYPE_CHECKING:
    from collections.abc import Callable

    from pullbox.core.metadata_proxy import ProxySettings, TrawlRoute

logger = structlog.get_logger(__name__)

SCRAPE_TIMEOUT_MS = 60_000
_RESPONSE_LIMIT = 8 * 1024 * 1024
_PROXY_AUTH = (
    "TRAWL could not sign in to the LOCG proxy. Check the proxy credentials in Settings > Metadata."
)


async def _resolve(host: str, port: int) -> frozenset[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_STREAM)
    return frozenset(str(info[4][0]) for info in infos)


def _local_address(remote: str, port: int) -> str:
    """Pullbox's own address on the network it shares with TRAWL."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect((remote, port))
        return str(probe.getsockname()[0])


class TrawlApiSession:
    """A curl-like client for the LOCG reader, backed by TRAWL's session API."""

    def __init__(self, route: TrawlRoute, upstream: ProxySettings) -> None:
        self._route = route
        self._upstream = upstream
        self._http = httpx.AsyncClient(
            base_url=str(httpx.URL(scheme="http", host=route.host, port=route.api_port)),
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(
                connect=5.0, read=SCRAPE_TIMEOUT_MS / 1000 + 30, write=10.0, pool=5.0
            ),
        )
        self._forwarder: LocgForwarder | None = None
        self._proxy_url = ""
        self._session: str | None = None
        self._lock = asyncio.Lock()

    async def _ensure(self) -> str:
        if self._session:
            return self._session
        if self._forwarder is None:
            try:
                clients = await _resolve(self._route.host, self._route.api_port)
                local = _local_address(next(iter(clients)), self._route.api_port)
            except (OSError, StopIteration):
                raise ConnectionError("TRAWL host could not be resolved") from None
            forwarder = LocgForwarder(self._upstream, clients, self._route.forwarder_port)
            await forwarder.start()
            self._forwarder = forwarder
            self._proxy_url = f"http://{local}:{forwarder.port}"
        session = f"pullbox-locg-{uuid.uuid4().hex[:12]}"
        try:
            response = await self._http.post(
                "/sessions", json={"id": session, "proxy": self._proxy_url}
            )
        except httpx.HTTPError:
            raise ConnectionError("TRAWL is unreachable") from None
        if response.status_code not in (200, 201):
            logger.warning("locg_trawl_session_refused", status=response.status_code)
            raise ConnectionError("TRAWL did not create a session")
        self._session = session
        logger.info("locg_trawl_session_created")
        return session

    async def _scrape(self, session: str, url: str, headers: dict[str, str]) -> httpx.Response:
        body = {"url": url, "headers": headers, "maxTier": 3, "maxTimeout": SCRAPE_TIMEOUT_MS}
        try:
            return await self._http.post(f"/sessions/{session}/scrape", json=body)
        except httpx.HTTPError:
            raise ConnectionError("TRAWL is unreachable") from None

    async def get(
        self,
        url: str,
        *,
        params: list[tuple[str, str]] | None = None,
        content_callback: Callable[[bytes], int],
        headers: dict[str, str] | None = None,
        **_: Any,
    ) -> SimpleNamespace:
        target = f"{url}?{urlencode(params)}" if params else url
        async with self._lock:
            session = await self._ensure()
            response = await self._scrape(session, target, dict(headers or {}))
            if response.status_code == 404:
                # Sessions expire when idle and vanish when TRAWL restarts.
                self._session = None
                session = await self._ensure()
                response = await self._scrape(session, target, dict(headers or {}))
        if len(response.content) > _RESPONSE_LIMIT:
            raise ValueError("TRAWL response exceeded the preview limit")
        try:
            data = response.json()
        except (ValueError, json.JSONDecodeError):
            data = {}
        if response.status_code != 200 or not isinstance(data, dict):
            error = str(data.get("error", "")) if isinstance(data, dict) else ""
            if "proxy-authentication" in error:
                raise LocgProxyError(_PROXY_AUTH)
            logger.warning("locg_trawl_scrape_failed", status=response.status_code)
            # A challenge TRAWL could not clear, a busy browser pool or a TRAWL fault:
            # pause like an LOCG outage rather than treating it as an access denial.
            return SimpleNamespace(status_code=503, headers={})
        status = data.get("statusCode")
        if not isinstance(status, int):
            return SimpleNamespace(status_code=503, headers={})
        html = data.get("html")
        content_callback((html if isinstance(html, str) else "").encode())
        return SimpleNamespace(status_code=status, headers={})

    async def close(self) -> None:
        session, self._session = self._session, None
        if session:
            with contextlib.suppress(httpx.HTTPError):
                await self._http.delete(f"/sessions/{session}")
        forwarder, self._forwarder = self._forwarder, None
        if forwarder is not None:
            await forwarder.close()
        await self._http.aclose()
