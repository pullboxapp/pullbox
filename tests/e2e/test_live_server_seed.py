"""Live-server setup and seed data must use the same pooled database safely."""

import asyncio
import errno
import socket

import pytest
from sqlalchemy import event

from pullbox.database import get_engine
from tests.e2e import conftest as server_fixtures

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module", autouse=True)
def server_socket_reservations():
    """Observe the actual socket handoff before Uvicorn starts listening."""
    reservations = []
    original_run = server_fixtures.uvicorn.Server.run

    def track_run(server, sockets=None):
        address = sockets[0].getsockname() if sockets else ("127.0.0.1", server.config.port)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as competitor:
            try:
                competitor.bind(address)
            except OSError as error:
                reservations.append(bool(sockets) and error.errno == errno.EADDRINUSE)
            else:
                reservations.append(False)
        original_run(server, sockets=sockets)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(server_fixtures.uvicorn.Server, "run", track_run)
        yield reservations


def test_live_server_keeps_its_socket_reserved_until_uvicorn_owns_it(
    live_server, server_socket_reservations
):
    assert server_socket_reservations == [True]


def test_library_seed_uses_live_servers_database_loop(live_server, request):
    engine = get_engine().sync_engine
    checkout_loops = set()

    def track_checkout(*_args):
        checkout_loops.add(asyncio.get_running_loop())

    event.listen(engine, "checkout", track_checkout)
    try:
        assert request.getfixturevalue("seeded_server") == live_server
    finally:
        event.remove(engine, "checkout", track_checkout)

    assert len(checkout_loops) == 1, "HTTP setup and seed must not share a pool across loops"
    assert next(iter(checkout_loops)).is_running()
