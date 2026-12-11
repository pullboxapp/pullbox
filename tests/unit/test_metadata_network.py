"""Regression checks for the offline metadata guard. No real sockets are opened."""

import httpx
import pytest

from tests.metadata_network import ProviderGuard


@pytest.mark.parametrize(
    "host", ["metron.cloud", "comicvine.gamespot.com", "www.comics.org", "beta.comics.org"]
)
async def test_real_httpx_transports_cannot_send_metadata_requests(
    host, metadata_network_guard, monkeypatch
):
    class NoNetwork:
        def handle_request(self, request):
            pytest.fail("Request reached the connection pool")

        async def handle_async_request(self, request):
            pytest.fail("Request reached the connection pool")

    request = httpx.Request("GET", f"https://{host}/api/arc/123/?key=private")
    with httpx.HTTPTransport() as transport, monkeypatch.context() as patch:
        patch.setattr(transport, "_pool", NoNetwork())
        with pytest.raises(httpx.ConnectError):
            transport.handle_request(request)
    async with httpx.AsyncHTTPTransport() as async_transport:
        with monkeypatch.context() as patch:
            patch.setattr(async_transport, "_pool", NoNetwork())
            with pytest.raises(httpx.ConnectError):
                await async_transport.handle_async_request(request)
    # Even when the service catches both errors, pytest still reports the leak.
    with pytest.raises(pytest.fail.Exception) as exc:
        metadata_network_guard.verify()
    assert host.split(".")[-2] in str(exc.value)
    assert "private" not in str(exc.value)


async def test_guard_preserves_local_fixtures_and_mock_provider_calls():
    guard = ProviderGuard()
    guard.check(httpx.Request("GET", "http://127.0.0.1:8585/?next=https://metron.cloud/"))
    transport = httpx.MockTransport(lambda request: httpx.Response(401))
    async with httpx.AsyncClient(transport=transport) as client:
        assert (await client.get("https://metron.cloud/api/arc/101/")).status_code == 401
    guard.verify()
