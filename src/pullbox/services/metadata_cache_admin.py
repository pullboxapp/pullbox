"""Aggregate cache diagnostics. Only normalized response rows can be removed."""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import case, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core import metadata_cache_metrics as metrics
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.services import locg_cover_holds
from pullbox.services.metadata_cache_policy import RESPONSES, capacity, entry_bytes, response_gate

PROVIDERS = {
    "comicvine": ("Comic Vine", ("comicvine_api", "comicvine")),
    "metron": ("Metron", ("metron_api",)),
    "gcd": ("GCD API", ("gcd_api_v2",)),
    "locg": ("LOCG", ("locg",)),
}


@dataclass(frozen=True)
class CacheRow:
    key: str
    label: str
    count: int
    expired: int
    size: int
    hits: int
    requests: int

    @property
    def reuse(self) -> str:
        total = self.hits + self.requests
        return f"{100 * self.hits / total:.0f}%" if total else "N/A"


@dataclass(frozen=True)
class CacheReport:
    rows: list[CacheRow]
    size: int
    budget: int
    expired: int


async def report(session: AsyncSession, *, locg: bool) -> CacheReport:
    now = datetime.now(UTC)
    stats = await session.execute(
        select(
            Entry.provider_name,
            func.count(),
            func.sum(case((Entry.expires_at <= now, 1), else_=0)),
            func.sum(entry_bytes(session)),
        )
        .where(RESPONSES)
        .group_by(Entry.provider_name)
    )
    grouped = {name: (int(count), int(expired), int(size)) for name, count, expired, size in stats}
    rows = []
    for key, (label, names) in PROVIDERS.items():
        if key == "locg" and not locg and key not in grouped:
            continue
        count, expired, size = (
            sum(grouped.get(name, (0, 0, 0))[i] for name in names) for i in range(3)
        )
        rows.append(
            CacheRow(
                key, label, count, expired, size, metrics.hits[names[0]], metrics.requests[names[0]]
            )
        )
    return CacheReport(rows, sum(r.size for r in rows), capacity(), sum(r.expired for r in rows))


async def clear(session: AsyncSession, target: str) -> None:
    if target == "expired":
        await session.execute(
            delete(Entry)
            .where(RESPONSES | locg_cover_holds.HOLDS, Entry.expires_at <= datetime.now(UTC))
            .execution_options(synchronize_session=False)
        )
        await session.commit()
        return
    names = PROVIDERS[target][1]
    gate = response_gate(session.bind, names[0])
    async with gate.lock:
        scope = Entry.provider_name.in_(names)
        if target == "locg":
            await locg_cover_holds.retain(session, scope, datetime.now(UTC))
        await session.execute(
            delete(Entry).where(RESPONSES, scope).execution_options(synchronize_session=False)
        )
        await session.commit()
        gate.generation = object()
