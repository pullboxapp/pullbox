"""Keep provider traffic inside test transports, including from the live E2E server."""

from __future__ import annotations

import re
from collections import deque
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx
import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import Route


PROVIDER_URL = re.compile(
    r"^https?://(?:[^/@]*@)?(?:[\w-]+\.)*"
    r"(metron\.cloud|comicvine\.gamespot\.com|comicvine\.com|comics\.org|"
    r"s3\.amazonaws\.com/comicgeeks|leagueofcomicgeeks\.(?:com|co\.uk))\.?(?::\d+)?(?:/|$)",
    re.IGNORECASE,
)


class ProviderGuard:
    def __init__(self) -> None:
        self.attempts: deque[str] = deque()

    def check(self, request: httpx.Request) -> None:
        if match := PROVIDER_URL.match(str(request.url)):
            self.attempts.append(match[1])
            raise httpx.ConnectError("External metadata request blocked by pytest", request=request)

    def abort_browser(self, route: Route) -> None:
        # Cover images can appear in synthetic search results. Never fetch them.
        if route.request.resource_type != "image":
            self.attempts.append(urlsplit(route.request.url).hostname or "metadata provider")
        route.abort()

    def verify(self) -> None:
        # A service may have handled the network error, or run on the server thread.
        if self.attempts:
            hosts = set()
            while self.attempts:
                hosts.add(self.attempts.popleft())
            pytest.fail("Unmocked metadata request blocked: " + ", ".join(sorted(hosts)))


@pytest.fixture(scope="session", autouse=True)
def metadata_network_guard() -> Iterator[ProviderGuard]:
    guard = ProviderGuard()
    send = httpx.HTTPTransport.handle_request
    send_async = httpx.AsyncHTTPTransport.handle_async_request

    def checked(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        guard.check(request)
        return send(transport, request)

    async def checked_async(
        transport: httpx.AsyncHTTPTransport, request: httpx.Request
    ) -> httpx.Response:
        guard.check(request)
        return await send_async(transport, request)

    with pytest.MonkeyPatch.context() as patch:
        try:
            from curl_cffi.requests import AsyncSession
        except ImportError:
            pass
        else:
            original_request = AsyncSession.request

            async def checked_curl(client, method, url, **kwargs):
                guard.check(httpx.Request(method, url))
                return await original_request(client, method, url, **kwargs)

            patch.setattr(AsyncSession, "request", checked_curl)
        patch.setattr(httpx.HTTPTransport, "handle_request", checked)
        patch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", checked_async)
        yield guard
        guard.verify()


@pytest.fixture(autouse=True)
def check_metadata_requests(metadata_network_guard: ProviderGuard) -> Iterator[None]:
    yield
    metadata_network_guard.verify()
