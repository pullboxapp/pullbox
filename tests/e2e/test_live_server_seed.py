"""Live-server setup and seed data must use the same pooled database safely."""

import asyncio

import pytest
from sqlalchemy import event

from pullbox.database import get_engine

pytestmark = pytest.mark.e2e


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
