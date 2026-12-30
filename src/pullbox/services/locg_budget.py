"""A per-installation LOCG request ledger, independent of disposable catalog data."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from random import randint
from typing import TYPE_CHECKING, ClassVar, Literal
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError

from pullbox.core import metadata_cache_metrics as metrics
from pullbox.core import provider_timing
from pullbox.core.metadata_scheduling import in_background_sync, interactive_pending, queue_wait
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.providers.metadata.locg import (
    CatalogPreviewError,
    LocgDeniedError,
    LocgPausedError,
    denial_detail,
    denial_message,
)
from pullbox.providers.metadata.locg_artwork import ArtworkRequest  # noqa: TC001 - Pydantic model

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from pullbox.schemas.series_metadata_links import LocgAccess

HOURLY_LIMIT = 120
INTERACTIVE_RESERVE = 20
BACKGROUND_LIMIT = HOURLY_LIMIT - INTERACTIVE_RESERVE
SEARCH_MIN_INTERVAL = 10
SEARCH_MAX_INTERVAL = 20
MIN_INTERVAL = 15
MAX_INTERVAL = 30
ARTWORK_INTERVAL = 5
ARTWORK_403_RETRY = 30
ARTWORK_MAX_ATTEMPTS = 3
_MAX_ARTWORK_FAILURES = 256
_LEDGER = "locg-budget-v1"
type Operation = Literal[
    "Search", "Catalog", "Issue details", "Series details", "Editions", "Issue counts"
]


def metadata_interval() -> int:
    """Draw once per completed attempt, never while checking the shared deadline."""
    return randint(MIN_INTERVAL, MAX_INTERVAL)


def search_interval() -> int:
    return randint(SEARCH_MIN_INTERVAL, SEARCH_MAX_INTERVAL)


def interactive_search(operation: Operation) -> bool:
    return not in_background_sync() and operation in ("Search", "Issue counts", "Editions")


def hourly_limit() -> int:
    return BACKGROUND_LIMIT if in_background_sync() else HOURLY_LIMIT


def check_priority() -> None:
    if (pending := interactive_pending.get()) and pending.is_set():
        raise LocgPausedError(MIN_INTERVAL, priority=True)


async def wait_for_spacing(delay: float) -> None:
    pending = interactive_pending.get()
    if pending is None:
        await asyncio.sleep(delay)
        return
    # Let the existing job checkpoint retry this step, without spending a
    # request or releasing a half-updated discovery cache to another caller.
    try:
        async with asyncio.timeout(delay):
            await pending.wait()
    except TimeoutError:
        return
    raise LocgPausedError(MIN_INTERVAL, priority=True)


@dataclass
class DetailTiming:
    wait: float = 0
    elapsed: float = 0
    spacing_until: datetime | None = None
    status: int | None = None
    operation: Operation | None = None
    failure: str | None = None


# The ledger is shared across operations. Only extend the calling lookup's deadline,
# never a concurrent lookup's, and only by the actual admission delay requested.
_detail: ContextVar[tuple[asyncio.Timeout, DetailTiming] | None] = ContextVar(
    "locg_detail", default=None
)


@asynccontextmanager
async def detail_timeout(seconds: float, timing: DetailTiming) -> AsyncIterator[None]:
    start = asyncio.get_running_loop().time()
    async with asyncio.timeout(seconds) as budget:

        @contextmanager
        def waiting() -> Iterator[None]:
            # Another series may be in its own spacing wait. Only
            # suspend this lookup's timer until it takes the discovery lock.
            deadline = budget.when()
            queued = asyncio.get_running_loop().time()
            budget.reschedule(None)
            try:
                yield
            finally:
                elapsed = asyncio.get_running_loop().time() - queued
                timing.wait += elapsed
                if deadline is not None:
                    budget.reschedule(deadline + elapsed)

        lane = queue_wait.set(waiting)
        token = _detail.set((budget, timing))
        try:
            yield
        finally:
            timing.elapsed = asyncio.get_running_loop().time() - start
            _detail.reset(token)
            queue_wait.reset(lane)


def access_kind(status: int | None, confirmed: bool | None) -> LocgAccess:
    if status == 403 and confirmed is True:
        return "challenge"
    return "denied" if status in (401, 403) else "unverified"


class _Usage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    next_send: AwareDatetime | None = None
    paused_until: AwareDatetime | None = None
    active_until: AwareDatetime | None = None
    hold: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    last_attempt: AwareDatetime | None = None
    last_status: int | None = None
    last_success: AwareDatetime | None = None
    cache_hits: int = Field(default=0, ge=0)
    total: int = Field(default=0, ge=0)

    def trim(self, now: datetime) -> None:
        if self.active_until and now >= self.active_until:
            self.active_until = None
        if self.next_send and now >= self.next_send:
            self.next_send = None
        if self.paused_until and now >= self.paused_until:
            self.paused_until = None


class Budget(_Usage):
    attempts: list[AwareDatetime] = Field(max_length=HOURLY_LIMIT)
    next_search: AwareDatetime | None = None
    # Older ledgers recorded the status alone. Do not infer a cause for those denials.
    challenge_confirmed: bool | None = Field(default=None, strict=True)
    operation: Operation | None = None

    @model_validator(mode="before")
    @classmethod
    def _read_prior_ledger(cls, data: object) -> object:
        # Ignore retired lab fields without resetting the pause or request window.
        retired = ("challenge_issue_id", "browser_views")
        if isinstance(data, dict):
            data = {k: v for k, v in data.items() if k not in retired}
            # A ledger from before split pacing has just one outstanding deadline.
            data.setdefault("next_search", data.get("next_send"))
        return data

    @property
    def access_kind(self) -> LocgAccess:
        return access_kind(self.last_status, self.challenge_confirmed)

    @property
    def used(self) -> int:
        return len(self.attempts)

    def quota_deadline(self, limit: int) -> datetime | None:
        if self.used < limit:
            return None
        # All requests count: at 120 used, 21 must expire before background work fits.
        return sorted(self.attempts)[-limit] + timedelta(hours=1)

    def _available(self, spacing: datetime | None, limit: int) -> datetime | None:
        quota = self.quota_deadline(limit)
        return max(
            (stamp for stamp in (self.paused_until, quota, self.active_until, spacing) if stamp),
            default=None,
        )

    @property
    def next_available(self) -> datetime | None:
        return self._available(self.next_send, hourly_limit())

    @property
    def search_available(self) -> datetime | None:
        return self._available(self.next_search, HOURLY_LIMIT)

    @property
    def background_available(self) -> datetime | None:
        return self._available(self.next_send, BACKGROUND_LIMIT)

    def trim(self, now: datetime) -> None:
        super().trim(now)
        if self.next_search and now >= self.next_search:
            self.next_search = None
        self.attempts = [stamp for stamp in self.attempts if stamp > now - timedelta(hours=1)]

    @property
    def last_denial(self) -> str:
        return denial_detail(self.challenge_confirmed) if self.last_status == 403 else ""

    @property
    def message(self) -> str:
        if self.last_status in (401, 403):
            return denial_message(self.last_status, self.challenge_confirmed)
        if self.operation is None:
            return "Live LOCG lookups paused after a previously reported access denial."
        return "Live LOCG lookups stopped after an unverified response."


def _now() -> datetime:
    return datetime.now(UTC)


class ArtworkDeferredError(Exception):
    """A provider gate, not a missing cover. No URLs or provider text in jobs."""

    def __init__(
        self,
        reason: Literal[
            "cooldown", "artwork_403", "access", "metadata", "proxy", "history", "disabled"
        ],
        until: datetime | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.until = until


class ArtworkFailure(BaseModel):
    attempts: int = Field(ge=1, le=ARTWORK_MAX_ATTEMPTS)
    at: AwareDatetime


class ArtworkUsage(_Usage):
    thumbnails: int = Field(default=0, ge=0)
    last_request: ArtworkRequest | None = None
    failures: dict[str, ArtworkFailure] = Field(
        default_factory=dict, max_length=_MAX_ARTWORK_FAILURES
    )
    last_denied: str | None = None
    backoff: int = Field(default=0, ge=0, le=3600)

    def trim(self, now: datetime) -> None:
        super().trim(now)
        # Older versions persisted a manual hold as well as a deadline. Keep
        # any outstanding deadline, including a longer server Retry-After.
        if self.hold and self.last_status == 403:
            self.hold = None
        self.failures = {
            key: entry for key, entry in self.failures.items() if entry.at > now - timedelta(days=1)
        }
        if self.last_denied not in self.failures:
            self.last_denied = None
            self.backoff = 0

    def exhausted(self, key: str) -> bool:
        failure = self.failures.get(key)
        return bool(failure and failure.attempts >= ARTWORK_MAX_ATTEMPTS)

    def gate(self) -> ArtworkDeferredError | None:
        if self.hold:
            return ArtworkDeferredError("access")
        if self.paused_until:
            return ArtworkDeferredError(
                "artwork_403" if self.last_status == 403 else "cooldown", self.paused_until
            )
        return None

    def record(
        self,
        now: datetime,
        status: int | None,
        pause: float,
        valid: bool,
        request: ArtworkRequest | None,
    ) -> None:
        self.last_status = status
        self.last_request = request
        self.next_send = now + timedelta(seconds=ARTWORK_INTERVAL)
        if valid:
            self.last_success = now
        key = f"{request.kind}:{request.image_id}" if request else ""
        previous = self.failures.get(key)
        if request and previous:
            request.attempt = min(previous.attempts + 1, ARTWORK_MAX_ATTEMPTS)
        if status == 401:
            self.hold = uuid4().hex
        elif status == 403 and not (request and request.result == "Missing image"):
            if request:
                if not previous and len(self.failures) >= _MAX_ARTWORK_FAILURES:
                    oldest = min(self.failures, key=lambda k: self.failures[k].at)
                    del self.failures[oldest]
                self.failures[key] = ArtworkFailure(attempts=request.attempt, at=now)
                request.exhausted = self.exhausted(key)
                if self.backoff or (self.last_denied and self.last_denied != key):
                    self.backoff = min(3600, max(300, 2 * self.backoff))
                self.last_denied = key
            if not request or not request.exhausted:
                pause = max(pause, ARTWORK_403_RETRY)
            pause = max(pause, self.backoff)
        elif valid or status == 404 or (request and request.result == "Missing image"):
            self.failures.pop(key, None)
            self.last_denied = None
            self.backoff = 0
        if pause:
            self.paused_until = max(self.paused_until or now, now + timedelta(seconds=pause))


class _Ledger[T: (Budget, ArtworkUsage)]:
    kind: ClassVar[str]
    model: type[T]
    initial: ClassVar[dict[str, object]]

    def __init__(
        self, factory: async_sessionmaker[AsyncSession], *, now: Callable[[], datetime] = _now
    ):
        self.factory = factory
        self.now = now

    @classmethod
    def _key(cls) -> dict[str, str]:
        return dict(provider_name="locg", cache_kind=cls.kind, cache_key="shared")

    async def diagnostics(self) -> T:
        try:
            async with asyncio.timeout(3), self.factory() as db:
                row = await db.scalar(select(Entry).filter_by(**self._key()))
                data = self.model.model_validate(row.payload if row else self.initial)
                data.trim(self.now())
                return data
        except (SQLAlchemyError, TimeoutError, ValidationError) as exc:
            raise CatalogPreviewError(
                "LOCG request history is unavailable. Live lookups paused."
            ) from exc

    @asynccontextmanager
    async def _locked(self) -> AsyncIterator[T]:
        # Acquire SQLite's writer slot (or the PostgreSQL row lock) before reading.
        # Never hold either during a wait or network request.
        try:
            async with asyncio.timeout(4), self.factory.begin() as db:
                insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
                now = self.now()
                await db.execute(
                    insert(Entry)
                    .values(
                        **self._key(),
                        request={},
                        payload=self.initial,
                        fetched_at=now,
                        expires_at=datetime.max.replace(tzinfo=UTC),
                    )
                    .on_conflict_do_nothing()
                )
                row = (
                    await db.scalars(select(Entry).filter_by(**self._key()).with_for_update())
                ).one()
                data = self.model.model_validate(row.payload)
                data.trim(self.now())
                yield data
                row.payload = data.model_dump(mode="json")
                row.fetched_at = self.now()
        except (SQLAlchemyError, TimeoutError, ValidationError) as exc:
            raise CatalogPreviewError(
                "LOCG request history is unavailable. Live lookups paused."
            ) from exc

    async def resume(self, hold: str) -> bool:
        async with self._locked() as data:
            if data.hold != hold or data.active_until:
                return False
            data.hold = None
            return True

    async def hit(self) -> None:
        try:
            async with self._locked() as data:
                data.cache_hits += 1
        except CatalogPreviewError:
            # An unavailable counter must not turn a cache hit into a network call.
            return


class ArtworkLedger(_Ledger[ArtworkUsage]):
    kind = "locg-artwork-budget-v1"
    model = ArtworkUsage
    initial: ClassVar[dict[str, object]] = {}

    async def reserve(
        self, *, full: bool, check_route: Callable[[], object], key: str = ""
    ) -> datetime | None:
        async with self._locked() as data:
            now = self.now()
            if data.exhausted(key):
                return None
            if gate := data.gate():
                raise gate
            if until := data.active_until or data.next_send:
                raise ArtworkDeferredError("cooldown", until)
            check_route()
            data.total += 1
            if not full:
                data.thumbnails += 1
            data.last_attempt = now
            data.last_status = None
            data.last_request = None
            # Survive a killed worker without letting the next reader overlap its timeout.
            data.active_until = now + timedelta(seconds=15)
        provider_timing.sent("locg_artwork")
        return now

    async def finish(
        self,
        started: datetime,
        status: int | None,
        *,
        pause: float,
        valid: bool,
        request: ArtworkRequest | None = None,
    ) -> ArtworkUsage:
        timer = provider_timing.received("locg_artwork")
        async with self._locked() as data:
            now = self.now()
            if data.last_attempt == started:
                data.active_until = None
                if timer and valid:
                    timer.observed_at = now
            data.record(now, status, pause, valid, request)
            return data


class LocgLedger(_Ledger[Budget]):
    kind = _LEDGER
    model = Budget
    initial: ClassVar[dict[str, object]] = {"attempts": []}

    async def hit(self) -> None:
        metrics.hits["locg"] += 1
        await super().hit()

    @property
    def artwork(self) -> ArtworkLedger:
        return ArtworkLedger(self.factory, now=self.now)

    async def reserve(
        self, operation: Operation, *, check_route: Callable[[], object] | None = None
    ) -> datetime:
        while True:
            async with self._locked() as data:
                now = self.now()
                if data.hold:
                    raise LocgDeniedError(
                        data.last_status, data.message, challenge_confirmed=data.challenge_confirmed
                    )
                for until in (data.paused_until, data.active_until):
                    if until and until > now:
                        raise LocgPausedError((until - now).total_seconds())
                if quota := data.quota_deadline(hourly_limit()):
                    raise LocgPausedError((quota - now).total_seconds(), hourly=True)
                check_priority()
                ready = data.next_search if interactive_search(operation) else data.next_send
                if not ready or ready <= now:
                    # A route disabled during the wait must not consume a slot.
                    if check_route is not None:
                        check_route()
                    data.attempts.append(now)
                    data.total += 1
                    data.operation = operation
                    data.last_attempt = now
                    data.last_status = None
                    data.challenge_confirmed = None
                    # A killed process leaves a bounded lease longer than the HTTP timeout.
                    data.active_until = now + timedelta(seconds=90)
                    if trace := _detail.get():
                        trace[1].operation = operation
                        trace[1].status = None
                    delay = 0.0
                else:
                    delay = (ready - now).total_seconds()
            if not delay:
                provider_timing.sent("locg")
                return now
            trace = _detail.get()
            if trace is None:
                await wait_for_spacing(delay)
                continue
            budget, timing = trace
            if delay > MAX_INTERVAL:
                raise LocgPausedError(delay)
            if (deadline := budget.when()) is not None:
                budget.reschedule(deadline + delay)
            start = asyncio.get_running_loop().time()
            timing.spacing_until = ready
            try:
                await wait_for_spacing(delay)
            finally:
                timing.spacing_until = None
                timing.wait += asyncio.get_running_loop().time() - start

    async def finish(
        self,
        started: datetime,
        status: int | None,
        *,
        pause: float = 0,
        hold: bool = False,
        challenge_confirmed: bool | None = None,
    ) -> int:
        timer = provider_timing.received("locg")
        if trace := _detail.get():
            trace[1].status = status
        async with self._locked() as data:
            now = self.now()
            current = bool(data.attempts) and data.attempts[-1] == started
            if current:
                data.active_until = None
            if current or hold:
                data.last_status = status
                data.challenge_confirmed = challenge_confirmed if status == 403 else None
            interval = metadata_interval()
            data.next_send = now + timedelta(seconds=interval)
            data.next_search = now + timedelta(seconds=search_interval())
            if status == 200:
                data.last_success = now
                if timer and current:
                    timer.observed_at = now
            if pause:
                data.paused_until = max(data.paused_until or now, now + timedelta(seconds=pause))
            if hold:
                data.hold = uuid4().hex
        return interval
