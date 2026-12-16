"""A per-installation LOCG request ledger, independent of disposable catalog data."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError

from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.providers.metadata.locg import (
    MIN_INTERVAL as MIN_INTERVAL,
)
from pullbox.providers.metadata.locg import (
    CatalogPreviewError,
    LocgDeniedError,
    LocgPausedError,
    denial_detail,
    denial_message,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

HOURLY_LIMIT = 60
_LEDGER = "locg-budget-v1"
type Operation = Literal["Search", "Catalog", "Issue details", "Editions", "Issue counts"]


class Budget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attempts: list[AwareDatetime] = Field(max_length=HOURLY_LIMIT)
    next_send: AwareDatetime | None = None
    paused_until: AwareDatetime | None = None
    active_until: AwareDatetime | None = None
    hold: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    last_attempt: AwareDatetime | None = None
    last_status: int | None = None
    # Older ledgers recorded the status alone. Do not infer a cause for those denials.
    challenge_confirmed: bool | None = Field(default=None, strict=True)
    operation: Operation | None = None
    last_success: AwareDatetime | None = None
    cache_hits: int = Field(default=0, ge=0)
    total: int = Field(default=0, ge=0)

    @property
    def used(self) -> int:
        return len(self.attempts)

    @property
    def next_available(self) -> datetime | None:
        quota = min(self.attempts) + timedelta(hours=1) if self.used >= HOURLY_LIMIT else None
        return max(
            (
                stamp
                for stamp in (self.paused_until, quota, self.active_until, self.next_send)
                if stamp
            ),
            default=None,
        )

    def trim(self, now: datetime) -> None:
        self.attempts = [stamp for stamp in self.attempts if stamp > now - timedelta(hours=1)]
        if self.active_until and now >= self.active_until:
            self.active_until = None
        if self.next_send and now >= self.next_send:
            self.next_send = None
        if self.paused_until and now >= self.paused_until:
            self.paused_until = None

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


class LocgLedger:
    def __init__(
        self, factory: async_sessionmaker[AsyncSession], *, now: Callable[[], datetime] = _now
    ):
        self.factory = factory
        self.now = now

    @staticmethod
    def _key() -> dict[str, str]:
        return dict(provider_name="locg", cache_kind=_LEDGER, cache_key="shared")

    async def diagnostics(self) -> Budget:
        try:
            async with asyncio.timeout(3), self.factory() as db:
                row = await db.scalar(select(Entry).filter_by(**self._key()))
                data = Budget.model_validate(row.payload) if row else Budget(attempts=[])
                data.trim(self.now())
                return data
        except (SQLAlchemyError, TimeoutError, ValidationError) as exc:
            raise CatalogPreviewError(
                "LOCG request history is unavailable. Live lookups paused."
            ) from exc

    @asynccontextmanager
    async def _locked(self) -> AsyncIterator[Budget]:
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
                        payload={"attempts": []},
                        fetched_at=now,
                        expires_at=datetime.max.replace(tzinfo=UTC),
                    )
                    .on_conflict_do_nothing()
                )
                row = (
                    await db.scalars(select(Entry).filter_by(**self._key()).with_for_update())
                ).one()
                data = Budget.model_validate(row.payload)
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
            if data.hold != hold:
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
                if data.used >= HOURLY_LIMIT:
                    raise LocgPausedError(
                        (min(data.attempts) + timedelta(hours=1) - now).total_seconds(), hourly=True
                    )
                if not data.next_send or data.next_send <= now:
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
                    return now
                delay = (data.next_send - now).total_seconds()
            await asyncio.sleep(delay)

    async def finish(
        self,
        started: datetime,
        status: int | None,
        *,
        pause: float = 0,
        hold: bool = False,
        challenge_confirmed: bool | None = None,
    ) -> None:
        async with self._locked() as data:
            now = self.now()
            current = bool(data.attempts) and data.attempts[-1] == started
            if current:
                data.active_until = None
            if current or hold:
                data.last_status = status
                data.challenge_confirmed = challenge_confirmed if status == 403 else None
            data.next_send = now + timedelta(seconds=MIN_INTERVAL)
            if status == 200:
                data.last_success = now
            if pause:
                data.paused_until = max(data.paused_until or now, now + timedelta(seconds=pause))
            if hold:
                data.hold = uuid4().hex
