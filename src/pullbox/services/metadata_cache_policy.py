"""Cache lifetime, storage accounting and eviction for disposable responses only."""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy import (
    LargeBinary,
    Text,
    bindparam,
    cast,
    delete,
    func,
    literal,
    or_,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from pullbox.config import get_settings
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.services import locg_cover_holds

SEARCH = timedelta(hours=24)
EMPTY = timedelta(minutes=15)
DETAIL = timedelta(days=30)
PROFILE = timedelta(days=7)
READ_KIND = "source-read-v1"
API_NAMES = ("comicvine_api", "metron_api", "gcd_api_v2")
LOCG_KINDS = ("locg-search-v1", "locg-catalog-v1", "locg-detail-v1")
LEGACY_KINDS = (
    "search_series",
    "search_series_globally",
    "search_story_arcs_page",
    "get_series",
    "get_issue",
    "get_issues_for_series",
    "get_issues_for_series_by_number",
)

# This table also stores access holds, quota ledgers and pending artwork jobs.
# Never delete by provider alone, even when the user clears the whole cache.
# Bind each value separately: the batched recency UPDATE cannot use expanding IN parameters.
RESPONSES = or_(
    Entry.provider_name.in_([literal(name) for name in API_NAMES])
    & (Entry.cache_kind == READ_KIND),
    (Entry.provider_name == "comicvine") & Entry.cache_kind.in_([literal(k) for k in LEGACY_KINDS]),
    (Entry.provider_name == "locg") & Entry.cache_kind.in_([literal(k) for k in LOCG_KINDS]),
)


def lifetime(operation: str, *, empty: bool = False) -> timedelta:
    if empty:
        return EMPTY
    if operation in ("issue_details", "get_issue"):
        return DETAIL
    if operation in ("series_details", "story_arc_details", "get_series"):
        return PROFILE
    return SEARCH


def capacity() -> int:
    return get_settings().metadata_cache_max_mb * 1024 * 1024


def entry_bytes(session: AsyncSession) -> ColumnElement[int]:
    # Count the UTF-8 request and response JSON, not storage-engine overhead.
    def size(column: ColumnElement[dict[str, Any]]) -> ColumnElement[int]:
        text = cast(column, Text)
        if session.get_bind().dialect.name == "postgresql":
            return func.octet_length(text)
        return func.length(cast(text, LargeBinary))

    return size(Entry.payload.expression) + size(Entry.request.expression)


@dataclass
class _Usage:
    recent: OrderedDict[int, datetime] = field(default_factory=OrderedDict)
    headroom: int = 0
    limit: int = 0


_usage: WeakKeyDictionary[AsyncEngine, _Usage] = WeakKeyDictionary()


@dataclass
class ResponseGate:
    """Serialize only the final cache write with an operator clear, never provider I/O."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    generation: object = field(default_factory=object)


_gates: WeakKeyDictionary[AsyncEngine, dict[str, ResponseGate]] = WeakKeyDictionary()


def response_gate(bind: AsyncEngine | AsyncConnection | None, source: str) -> ResponseGate:
    engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    if engine is None:
        raise ValueError("Metadata cache requires a database")
    name = "comicvine_api" if source == "comicvine" else source
    gates = _gates.setdefault(engine, {})
    if name not in gates:
        gates[name] = ResponseGate()
    return gates[name]


def touch(session: AsyncSession, row: Entry, now: datetime) -> None:
    # A cache hit must not take SQLite's writer slot. Flush recency on the next store.
    if isinstance(session.bind, AsyncEngine):
        recent = _usage.setdefault(session.bind, _Usage()).recent
        recent[row.id] = now
        recent.move_to_end(row.id)
        if len(recent) > 512:
            recent.popitem(last=False)


async def trim(session: AsyncSession, now: datetime, added_bytes: int) -> None:
    limit = capacity()
    usage = (
        _usage.setdefault(session.bind, _Usage())
        if isinstance(session.bind, AsyncEngine)
        else _Usage()
    )
    if usage.recent:
        touches = list(usage.recent.items())
        usage.recent.clear()
        connection = await session.connection()
        await connection.execute(
            update(Entry)
            .where(
                Entry.id == bindparam("touched_id"),
                Entry.updated_at <= bindparam("touched_at"),
                RESPONSES,
            )
            .values(updated_at=bindparam("touched_at")),
            [{"touched_id": key, "touched_at": stamp} for key, stamp in touches],
        )
    await session.execute(
        delete(Entry).where(RESPONSES | locg_cover_holds.HOLDS, Entry.expires_at <= now)
    )
    # Avoid scanning the full cache on every import. Overcount replacements and
    # reconcile at least once per MiB, and always as the budget approaches.
    if usage.limit == limit and usage.headroom >= added_bytes:
        usage.headroom -= added_bytes
        return
    usage.limit = limit
    usage.headroom = 0
    size = entry_bytes(session)
    total = int(await session.scalar(select(func.sum(size)).where(RESPONSES)) or 0)
    if total > limit:
        ranked = (
            select(
                Entry.id,
                func.sum(size)
                .over(order_by=(Entry.updated_at.desc(), Entry.id.desc()))
                .label("size"),
            )
            .where(RESPONSES)
            .subquery()
        )
        victims = Entry.id.in_(select(ranked.c.id).where(ranked.c.size > limit))
        await locg_cover_holds.retain(session, victims, now)
        await session.execute(
            delete(Entry).where(victims).execution_options(synchronize_session=False)
        )
    else:
        usage.headroom = min(limit - total, 1024 * 1024)
