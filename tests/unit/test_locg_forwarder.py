"""The LOCG forwarder only tunnels TRAWL to LOCG and Cloudflare, adding upstream credentials."""

import asyncio
import base64

import pytest

from pullbox.core.metadata_proxy import ProxySettings
from pullbox.services.locg_forwarder import LocgForwarder, allowed_target


@pytest.mark.parametrize(
    ("host", "port", "allowed"),
    [
        ("leagueofcomicgeeks.com", 443, True),
        ("www.leagueofcomicgeeks.com", 443, True),
        ("LEAGUEOFCOMICGEEKS.COM.", 443, True),
        ("challenges.cloudflare.com", 443, True),
        ("brunhild.challenges.cloudflare.com", 443, True),
        ("evilchallenges.cloudflare.com", 443, False),
        ("leagueofcomicgeeks.com", 80, False),
        ("evil-leagueofcomicgeeks.com", 443, False),
        ("leagueofcomicgeeks.com.evil.test", 443, False),
        ("cloudflare.com", 443, False),
        ("example.com", 443, False),
    ],
)
def test_destination_allowlist(host, port, allowed):
    assert allowed_target(host, port) is allowed


class FakeUpstream:
    """A minimal HTTP CONNECT proxy that records what it receives and echoes tunnel data."""

    def __init__(self, status=b"200 Connection established"):
        self.status = status
        self.heads: list[bytes] = []
        self.server: asyncio.Server | None = None

    async def handle(self, reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        self.heads.append(head)
        writer.write(b"HTTP/1.1 " + self.status + b"\r\n\r\n")
        await writer.drain()
        if self.status.startswith(b"200"):
            while data := await reader.read(1024):
                writer.write(b"echo:" + data)
                await writer.drain()
        writer.close()

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()

    @property
    def port(self):
        return self.server.sockets[0].getsockname()[1]


async def start(upstream: FakeUpstream, allowed=frozenset({"127.0.0.1"}), **settings):
    proxy = ProxySettings(
        enabled=True,
        host="127.0.0.1",
        port=upstream.port,
        locg=True,
        **settings,
    )
    forwarder = LocgForwarder(proxy, allowed, 0, bind="127.0.0.1")
    await forwarder.start()
    return forwarder


async def request(port: int, head: bytes):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(head)
    await writer.drain()
    return reader, writer


async def test_tunnels_to_locg_and_adds_upstream_credentials():
    from pydantic import SecretStr

    async with FakeUpstream() as upstream:
        forwarder = await start(
            upstream, username=SecretStr("fixture-user"), password=SecretStr("fixture-p@ss")
        )
        try:
            reader, writer = await request(
                forwarder.port,
                b"CONNECT leagueofcomicgeeks.com:443 HTTP/1.1\r\n"
                b"Host: leagueofcomicgeeks.com:443\r\n\r\n",
            )
            status = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            assert status.startswith(b"HTTP/1.1 200")
            writer.write(b"hello")
            await writer.drain()
            assert await asyncio.wait_for(reader.read(1024), 5) == b"echo:hello"
            writer.close()
        finally:
            await forwarder.close()
    (head,) = upstream.heads
    assert head.startswith(b"CONNECT leagueofcomicgeeks.com:443 HTTP/1.1\r\n")
    token = base64.b64encode(b"fixture-user:fixture-p@ss")
    assert b"Proxy-Authorization: Basic " + token in head


@pytest.mark.parametrize(
    ("head", "reply"),
    [
        (b"CONNECT example.com:443 HTTP/1.1\r\n\r\n", b"HTTP/1.1 403"),
        (b"CONNECT leagueofcomicgeeks.com:80 HTTP/1.1\r\n\r\n", b"HTTP/1.1 403"),
        (b"GET http://leagueofcomicgeeks.com/ HTTP/1.1\r\n\r\n", b"HTTP/1.1 405"),
    ],
)
async def test_refuses_other_targets_and_methods_without_contacting_upstream(head, reply):
    async with FakeUpstream() as upstream:
        forwarder = await start(upstream)
        try:
            reader, writer = await request(forwarder.port, head)
            assert (await asyncio.wait_for(reader.read(), 5)).startswith(reply)
            writer.close()
        finally:
            await forwarder.close()
    assert upstream.heads == []


async def test_refuses_clients_other_than_trawl():
    async with FakeUpstream() as upstream:
        forwarder = await start(upstream, allowed=frozenset({"10.0.0.9"}))
        try:
            reader, writer = await request(
                forwarder.port, b"CONNECT leagueofcomicgeeks.com:443 HTTP/1.1\r\n\r\n"
            )
            try:
                closed = await asyncio.wait_for(reader.read(), 5) == b""
            except ConnectionResetError:
                closed = True
            assert closed
            writer.close()
        finally:
            await forwarder.close()
    assert upstream.heads == []


async def test_upstream_refusal_is_a_bad_gateway():
    async with FakeUpstream(status=b"407 Proxy Authentication Required") as upstream:
        forwarder = await start(upstream)
        try:
            reader, writer = await request(
                forwarder.port, b"CONNECT challenges.cloudflare.com:443 HTTP/1.1\r\n\r\n"
            )
            assert (await asyncio.wait_for(reader.read(), 5)).startswith(b"HTTP/1.1 502")
            writer.close()
        finally:
            await forwarder.close()


def test_socks_upstream_and_missing_trawl_address_are_rejected():
    socks = ProxySettings(enabled=True, host="proxy.test", scheme="socks5", locg=True)
    with pytest.raises(ValueError, match="HTTP or HTTPS"):
        LocgForwarder(socks, frozenset({"127.0.0.1"}), 0)
    http = ProxySettings(enabled=True, host="proxy.test", locg=True)
    with pytest.raises(ValueError, match="TRAWL"):
        LocgForwarder(http, frozenset(), 0)
