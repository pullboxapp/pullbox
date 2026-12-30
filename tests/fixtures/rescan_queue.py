"""Exercise a real queue cancellation read while Rescan holds its savepoint."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
from unittest.mock import patch

from pullbox.services import series_rescan_registration
from pullbox.utilities.models import UtilityJob


@contextmanager
def poll_during_registration(factory):
    register = series_rescan_registration.register_library_file
    registering = asyncio.Event()
    poll_closed = asyncio.Event()

    async def hold_registration(session, *args, **kwargs):
        record = await register(session, *args, **kwargs)
        assert session.in_nested_transaction()
        registering.set()
        async with asyncio.timeout(5):
            await poll_closed.wait()
        return record

    @asynccontextmanager
    async def observed_factory():
        during_registration = registering.is_set()
        async with factory() as session:
            yield session
            read_job = during_registration and any(
                isinstance(row, UtilityJob) for row in session.identity_map.values()
            )
        # Closing the reader, not just running its SELECT, used to roll back the writer.
        if read_job:
            poll_closed.set()

    with patch.object(series_rescan_registration, "register_library_file", hold_registration):
        yield observed_factory
    assert poll_closed.is_set(), "No cancellation read completed during registration"
