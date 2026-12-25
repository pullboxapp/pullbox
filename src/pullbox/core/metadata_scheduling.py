"""Admission and bounded parallel reads for interactive metadata synchronization."""

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator, Sequence
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from typing import Any
from weakref import WeakValueDictionary

_background = ContextVar("series_sync", default=False)
interactive_pending = ContextVar[asyncio.Event | None]("interactive_pending", default=None)
queue_wait = ContextVar[Callable[[], AbstractContextManager[None]]](
    "metadata_queue_wait", default=nullcontext
)


def in_background_sync() -> bool:
    return _background.get()


@contextmanager
def background_sync() -> Iterator[None]:
    token = _background.set(True)
    try:
        yield
    finally:
        _background.reset(token)


class ProviderLane:
    """One background read per source. Give interactive callers the next turn."""

    def __init__(self, *, exclusive: bool = False) -> None:
        self._exclusive = exclusive
        self._background_active = False
        self._interactive = 0
        self._waiting = 0
        self._changed = asyncio.Condition()
        self._pending = asyncio.Event()

    @asynccontextmanager
    async def turn(self) -> AsyncIterator[None]:
        background = _background.get()
        async with self._changed:
            if background:
                if self._background_active or self._interactive or self._waiting:
                    waiting = queue_wait.get()
                    with waiting():
                        await self._changed.wait_for(
                            lambda: (
                                not (self._background_active or self._interactive or self._waiting)
                            )
                        )
                self._background_active = True
            else:
                self._waiting += 1
                self._pending.set()
                try:
                    # Preserve existing concurrent foreground reads and account probes.
                    await self._changed.wait_for(
                        lambda: (
                            not self._background_active
                            and not (self._exclusive and self._interactive)
                        )
                    )
                    self._interactive += 1
                finally:
                    self._waiting -= 1
                    if not self._waiting:
                        self._pending.clear()
                    self._changed.notify_all()
        # An exclusive background turn can span several requests. Let its
        # admission check yield between requests, never during provider I/O.
        token = interactive_pending.set(self._pending) if background and self._exclusive else None
        try:
            yield
        finally:
            if token is not None:
                interactive_pending.reset(token)
            async with self._changed:
                if background:
                    self._background_active = False
                else:
                    self._interactive -= 1
                self._changed.notify_all()


# Registries are short lived. Share admission across them, never across event loops.
_lanes: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, str], ProviderLane] = (
    WeakValueDictionary()
)


def provider_lane(source: str) -> ProviderLane:
    key = asyncio.get_running_loop(), source
    if (lane := _lanes.get(key)) is None:
        lane = _lanes[key] = ProviderLane()
    return lane


async def ordered_reads[T, R](
    sources: Sequence[T], read: Callable[[T], Coroutine[Any, Any, R]]
) -> list[R]:
    """Join a bounded provider round in policy order, draining siblings on failure."""
    if len(sources) == 1:
        return [await read(sources[0])]
    tasks = [asyncio.create_task(read(source)) for source in sources]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
