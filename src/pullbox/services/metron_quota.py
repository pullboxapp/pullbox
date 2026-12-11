"""Account-scoped Metron response headers. Never store URLs or raw headers."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import structlog
from pydantic import AwareDatetime, BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError

from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.schemas.metadata_sources import MetronQuota, QuotaWindow

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = structlog.get_logger(__name__)
_KIND = "metron-quota-v1"


class MetronBudget(BaseModel):
    quota: MetronQuota = Field(default_factory=MetronQuota)
    next_send: AwareDatetime | None = None
    blocked_until: AwareDatetime | None = None

    def current(self, now: datetime) -> MetronQuota:
        def active(window: QuotaWindow | None) -> QuotaWindow | None:
            return window if window and window.reset_at > now else None

        return MetronQuota(burst=active(self.quota.burst), daily=active(self.quota.daily))


async def read_budget(session: AsyncSession, key: str) -> MetronBudget:
    payload = await session.scalar(
        select(Entry.payload).where(
            Entry.provider_name == "metron_api",
            Entry.cache_kind == _KIND,
            Entry.cache_key == key,
            Entry.expires_at > datetime.now(UTC),
        )
    )
    if payload is not None:
        try:
            return MetronBudget.model_validate(payload)
        except ValidationError:
            logger.warning("metron_quota_cache_invalid")
    return MetronBudget()


class MetronQuotaStore:
    def __init__(self, factory: async_sessionmaker[AsyncSession], key: str) -> None:
        self.factory = factory
        self.key = key

    async def load(self) -> MetronBudget:
        async with asyncio.timeout(2), self.factory() as session:
            return await read_budget(session, self.key)

    async def save(self, budget: MetronBudget) -> None:
        now = datetime.now(UTC)
        try:
            async with asyncio.timeout(2), self.factory.begin() as session:
                insert = (
                    pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
                )
                values = dict(
                    payload=budget.model_dump(mode="json"),
                    fetched_at=now,
                    expires_at=now + timedelta(days=7),
                )
                statement = insert(Entry).values(
                    provider_name="metron_api",
                    cache_kind=_KIND,
                    cache_key=self.key,
                    request={},
                    **values,
                )
                await session.execute(
                    statement.on_conflict_do_update(
                        index_elements=[Entry.provider_name, Entry.cache_kind, Entry.cache_key],
                        set_=values,
                    )
                )
        except (SQLAlchemyError, TimeoutError):
            # A cache failure must not replay an already completed network request.
            logger.warning("metron_quota_store_failed")
