"""A narrow CONNECT forwarder so TRAWL's browser can leave through an authenticated proxy.

TRAWL's browser tiers cannot authenticate to an upstream proxy, so TRAWL connects here
without credentials and Pullbox adds them on the way out. The forwarder is deliberately
narrow, because an unauthenticated proxy must never become an open one:

* it accepts connections only from TRAWL's resolved addresses,
* it only tunnels HTTPS (CONNECT to port 443),
* it only reaches LOCG and Cloudflare's challenge host,
* it never logs or forwards the upstream credentials to TRAWL.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import ssl
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from pullbox.core.metadata_proxy import ProxySettings

logger = structlog.get_logger(__name__)

# Cloudflare serves challenges from challenges.cloudflare.com and its subdomains.
ALLOWED_DOMAINS = ("leagueofcomicgeeks.com", "challenges.cloudflare.com")
MAX_HEAD_BYTES = 8192
HEAD_TIMEOUT = 10.0
CONNECT_TIMEOUT = 15.0
IDLE_TIMEOUT = 120.0
MAX_CONNECTIONS = 32
_ESTABLISHED = b"HTTP/1.1 200 Connection established\r\n\r\n"


def allowed_target(host: str, port: int) -> bool:
    host = host.lower().rstrip(".")
    if port != 443 or not host:
        return False
    return any(host == domain or host.endswith("." + domain) for domain in ALLOWED_DOMAINS)


def _client_ip(raw: object) -> str | None:
    if not isinstance(raw, tuple) or not raw:
        return None
    try:
        address = ipaddress.ip_address(str(raw[0]))
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return str(address)


def _parse_connect(head: bytes) -> tuple[str, int] | None:
    line = head.split(b"\r\n", 1)[0].decode("latin-1")
    parts = line.split(" ")
    if len(parts) != 3 or parts[0] != "CONNECT" or not parts[2].startswith("HTTP/1."):
        return None
    host, _, port = parts[1].rpartition(":")
    if not host or not port.isdigit() or host.startswith("["):
        return None
    return host, int(port)


async def _reply(writer: asyncio.StreamWriter, status: str) -> None:
    with contextlib.suppress(ConnectionError, OSError):
        writer.write(
            f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode()
        )
        await writer.drain()


async def _pipe(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
    try:
        while data := await asyncio.wait_for(source.read(65536), IDLE_TIMEOUT):
            sink.write(data)
            await sink.drain()
    except (TimeoutError, ConnectionError, OSError, asyncio.IncompleteReadError):
        pass
    finally:
        with contextlib.suppress(ConnectionError, OSError, RuntimeError):
            if sink.can_write_eof():
                sink.write_eof()


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(ConnectionError, OSError, ssl.SSLError):
        await writer.wait_closed()


class LocgForwarder:
    """Listen on the container network for TRAWL and tunnel through ``upstream``."""

    def __init__(
        self,
        upstream: ProxySettings,
        allowed_clients: frozenset[str],
        port: int,
        *,
        bind: str = "0.0.0.0",  # TRAWL runs in another container.
    ) -> None:
        if upstream.scheme not in ("http", "https"):
            raise ValueError("The LOCG forwarder needs an HTTP or HTTPS upstream proxy.")
        if not allowed_clients:
            raise ValueError("The LOCG forwarder needs TRAWL's address.")
        self._upstream = upstream
        self._allowed = allowed_clients
        self._port = port
        self._bind = bind
        self._server: asyncio.Server | None = None
        self._slots = asyncio.Semaphore(MAX_CONNECTIONS)
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def port(self) -> int:
        return self._port

    async def start(self) -> None:
        if self._server is None:
            self._server = await asyncio.start_server(
                self._accept, self._bind, self._port, limit=MAX_HEAD_BYTES * 2
            )
            sockets = self._server.sockets or ()
            if sockets:
                self._port = sockets[0].getsockname()[1]
            logger.info("locg_forwarder_started", port=self._port)

    async def close(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
            for task in list(self._tasks):
                task.cancel()
            with contextlib.suppress(Exception):
                await server.wait_closed()
            logger.info("locg_forwarder_stopped")

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        try:
            await self._handle(reader, writer)
        finally:
            if task is not None:
                self._tasks.discard(task)
            await _close(writer)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        client = _client_ip(writer.get_extra_info("peername"))
        if client not in self._allowed:
            logger.warning("locg_forwarder_client_refused", client=client)
            return
        if self._slots.locked():
            await _reply(writer, "503 Service Unavailable")
            return
        async with self._slots:
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT)
            except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                await _reply(writer, "400 Bad Request")
                return
            target = _parse_connect(head)
            if target is None:
                await _reply(writer, "405 Method Not Allowed")
                return
            host, port = target
            if not allowed_target(host, port):
                logger.warning("locg_forwarder_target_refused", host=host[:253], port=port)
                await _reply(writer, "403 Forbidden")
                return
            upstream = await self._open_upstream(host, port)
            if upstream is None:
                await _reply(writer, "502 Bad Gateway")
                return
            up_reader, up_writer = upstream
            try:
                writer.write(_ESTABLISHED)
                await writer.drain()
                await asyncio.gather(_pipe(reader, up_writer), _pipe(up_reader, writer))
            finally:
                await _close(up_writer)

    async def _open_upstream(
        self, host: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
        proxy = self._upstream
        context = ssl.create_default_context() if proxy.scheme == "https" else None
        try:
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(
                    proxy.host,
                    proxy.port,
                    ssl=context,
                    server_hostname=proxy.host if context else None,
                    limit=MAX_HEAD_BYTES * 2,
                ),
                CONNECT_TIMEOUT,
            )
        except (TimeoutError, OSError):
            logger.warning("locg_forwarder_upstream_unreachable")
            return None
        lines = [f"CONNECT {host}:{port} HTTP/1.1", f"Host: {host}:{port}"]
        user, password = proxy.auth
        if user:
            token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
            lines.append(f"Proxy-Authorization: Basic {token}")
        try:
            up_writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
            await up_writer.drain()
            reply = await asyncio.wait_for(up_reader.readuntil(b"\r\n\r\n"), CONNECT_TIMEOUT)
        except (TimeoutError, OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            logger.warning("locg_forwarder_upstream_failed")
            await _close(up_writer)
            return None
        status = reply.split(b"\r\n", 1)[0].split(b" ")
        code = status[1].decode("ascii", "replace") if len(status) > 1 else "?"
        if code != "200":
            logger.warning("locg_forwarder_upstream_refused", status=code)
            await _close(up_writer)
            return None
        return up_reader, up_writer
