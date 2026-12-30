"""Request timing local to a single live check, never shared across jobs."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from time import perf_counter


@dataclass(frozen=True)
class LatencySample:
    source: str
    observed_at: datetime
    response_time_ms: float


@dataclass
class RequestTimer:
    source: str
    started: float | None = None
    elapsed_ms: float | None = None
    observed_at: datetime | None = None

    def sample(self, observed_at: datetime | None = None) -> LatencySample | None:
        stamp = observed_at or self.observed_at
        if stamp is None or self.elapsed_ms is None:
            return None
        return LatencySample(self.source, stamp, self.elapsed_ms)


_current: ContextVar[RequestTimer | None] = ContextVar("provider_health_timer", default=None)


@contextmanager
def measure(source: str) -> Iterator[RequestTimer]:
    timer = RequestTimer(source)
    token = _current.set(timer)
    try:
        yield timer
    finally:
        _current.reset(token)


def sent(source: str) -> None:
    """Start after admission. A retry measures only its own exchange."""
    timer = _current.get()
    if timer is not None and timer.source == source:
        timer.started = perf_counter()
        timer.elapsed_ms = None


def received(source: str) -> RequestTimer | None:
    timer = _current.get()
    if timer is None or timer.source != source or timer.started is None:
        return None
    timer.elapsed_ms = round((perf_counter() - timer.started) * 1000, 3)
    timer.started = None
    return timer
