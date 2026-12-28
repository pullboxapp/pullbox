"""Aggregate cache diagnostics. Only normalized response rows can be removed."""

from collections import defaultdict
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched
from typing import Literal

from sqlalchemy import case, delete, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core import metadata_cache_metrics as metrics
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.providers.metadata.locg import CATALOG_TTL
from pullbox.services import locg_cover_holds
from pullbox.services.locg_cache import DETAIL_TTL
from pullbox.services.metadata_cache_policy import (
    READ_KIND,
    RESPONSES,
    capacity,
    entry_bytes,
    response_gate,
)
from pullbox.services.metadata_read_cache import response_status
from pullbox.services.metadata_sources import read_source_policies

PROVIDERS = {
    "comicvine": ("Comic Vine", ("comicvine_api", "comicvine")),
    "metron": ("Metron", ("metron_api",)),
    "gcd": ("GCD API", ("gcd_api_v2",)),
    "locg": ("LOCG", ("locg",)),
}


type Status = Literal["reusable", "expired", "obsolete", "retained", "unverified"]


@dataclass(kw_only=True)
class _Inventory:
    count: int = 0
    reusable: int = 0
    expired: int = 0
    obsolete: int = 0
    retained: int = 0
    unverified: int = 0
    size: int = 0
    obsolete_size: int = 0
    expired_size: int = 0

    def add(self, status: Status, size: int) -> None:
        self.count += 1
        self.size += size
        if status == "expired":
            self.expired += 1
            self.expired_size += size
        elif status == "obsolete":
            self.obsolete += 1
            self.obsolete_size += size
        elif status == "retained":
            self.retained += 1
        elif status == "unverified":
            self.unverified += 1
        else:
            self.reusable += 1


@dataclass
class CacheRow(_Inventory):
    key: str
    label: str
    hits: int
    requests: int

    @property
    def reuse(self) -> str:
        total = self.hits + self.requests
        return f"{100 * self.hits / total:.0f}%" if total else "N/A"


@dataclass
class CacheReport(_Inventory):
    rows: list[CacheRow]
    budget: int


async def _inventory(
    session: AsyncSession, *, candidates_only: bool = False
) -> AsyncIterator[tuple[str, str, Status, int]]:
    """Read bounded batches of keys, never the response bodies or any provider."""
    now = datetime.now(UTC)
    revisions = {
        p.source.value: p.cache_revision
        for p in await read_source_policies(session)
        if not p.configuration_status
    }
    query = select(
        Entry.provider_name,
        Entry.cache_kind,
        Entry.cache_key,
        Entry.request,
        Entry.fetched_at,
        Entry.expires_at,
        literal(0) if candidates_only else entry_bytes(session),
    ).where(RESPONSES)
    if candidates_only:
        query = query.where(Entry.cache_kind == READ_KIND, Entry.expires_at > now)
    rows = await session.stream(query.execution_options(yield_per=400))
    async for name, kind, key, request, fetched, expires, size in rows:
        status: Status
        if expires <= now:
            status = "expired"
        elif fetched > now:
            status = "unverified"
        elif kind == READ_KIND:
            status = response_status(MetadataSource(name), revisions.get(name, 0), key, request)
        elif (kind == "locg-catalog-v1" and fetched <= now - CATALOG_TTL) or (
            kind == "locg-detail-v1" and fetched <= now - DETAIL_TTL
        ):
            status = "retained"
        else:
            status = "reusable"
        yield name, key, status, size


async def report(session: AsyncSession, *, locg: bool, detailed: bool = True) -> CacheReport:
    rows = [
        CacheRow(key, label, metrics.hits[names[0]], metrics.requests[names[0]])
        for key, (label, names) in PROVIDERS.items()
    ]
    by_name = {name: row for row in rows for name in PROVIDERS[row.key][1]}
    result = CacheReport(rows, capacity())
    if detailed:
        async for name, _, status, size in _inventory(session):
            by_name[name].add(status, size)
            result.add(status, size)
    else:
        # Settings needs totals only. Avoid loading individual keys on every visit.
        stats = await session.execute(
            select(
                Entry.provider_name,
                func.count(),
                func.sum(case((Entry.expires_at <= datetime.now(UTC), 1), else_=0)),
                func.sum(entry_bytes(session)),
            )
            .where(RESPONSES)
            .group_by(Entry.provider_name)
        )
        for name, count, expired, size in stats:
            for totals in (by_name[name], result):
                totals.count += int(count)
                totals.expired += int(expired)
                totals.size += int(size)
    if not locg and not by_name["locg"].count:
        rows.remove(by_name["locg"])
    return result


async def _clear_obsolete(session: AsyncSession) -> None:
    # Reassess on submit. A response key binds source, revision, operation and
    # request, unlike a row ID which SQLite can recycle during a concurrent clear.
    obsolete: dict[str, list[str]] = defaultdict(list)
    async for name, key, status, _ in _inventory(session, candidates_only=True):
        if status == "obsolete":
            obsolete[name].append(key)
    for name, keys in obsolete.items():
        for batch in batched(keys, 400):
            await session.execute(
                delete(Entry)
                .where(
                    Entry.provider_name == name,
                    Entry.cache_kind == READ_KIND,
                    Entry.cache_key.in_(batch),
                    Entry.expires_at > datetime.now(UTC),
                )
                .execution_options(synchronize_session=False)
            )


async def clear(session: AsyncSession, target: str) -> None:
    if target == "obsolete":
        await _clear_obsolete(session)
        await session.commit()
        return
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
