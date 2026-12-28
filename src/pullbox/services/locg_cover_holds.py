"""Retain only time-limited placeholder IDs when disposable catalogs are removed."""

import json
from collections import Counter
from datetime import datetime
from itertools import batched

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.providers.metadata.locg import CatalogPage, CatalogPreviewError, Publication

KIND = "locg-missing-cover-v1"
_CATALOG = "locg-catalog-v1"
HOLDS = (Entry.provider_name == "locg") & (Entry.cache_kind == KIND)


def placeholder(item: Publication) -> bool:
    return (
        item.variant_of is None and "cover_id" in item.model_fields_set and item.cover_id != item.id
    )


async def supersede(db: AsyncSession, page: CatalogPage) -> None:
    # Page zero starts a new catalog generation. A later page may also replace
    # a previously evicted page within the current generation.
    prefix = f"{page.series_id}:"
    if not page.offset:
        await db.execute(delete(Entry).where(HOLDS, Entry.cache_key.startswith(prefix)))
    else:
        for batch in batched(page.items, 400):
            keys = [f"{prefix}{item.id}" for item in batch]
            await db.execute(delete(Entry).where(HOLDS, Entry.cache_key.in_(keys)))


async def retain(db: AsyncSession, scope: ColumnElement[bool], now: datetime) -> None:
    """Include sibling pages if eviction would discard their generation anchor."""
    catalogs = select(Entry.cache_key).where(
        Entry.provider_name == "locg",
        Entry.cache_kind == _CATALOG,
        Entry.expires_at > now,
        Entry.fetched_at <= now,
    )
    removed = set(await db.scalars(catalogs.where(scope)))
    if not removed:
        return
    parents = {key.partition(":")[0] for key in removed}
    # Read only the affected catalogs, with page zero before its siblings.
    keys = sorted(key for key in await db.scalars(catalogs) if key.partition(":")[0] in parents)
    anchors: dict[str, tuple[str, datetime]] = {}
    seen: Counter[str] = Counter()
    holds: dict[str, tuple[datetime, datetime]] = {}
    invalid: set[str] = set()
    for batch in batched(keys, 400):
        rows = await db.execute(
            catalogs.add_columns(Entry.payload, Entry.fetched_at, Entry.expires_at)
            .where(Entry.cache_key.in_(batch))
            .order_by(Entry.cache_key)
        )
        for key, payload, stamp, expiry in rows:
            parent = key.partition(":")[0]
            first = f"{parent}:0"
            try:
                generation = payload["generation"]
                if key == first and isinstance(generation, str) and generation:
                    anchors[parent] = generation, expiry
                if parent not in anchors or generation != anchors[parent][0]:
                    continue
                page = CatalogPage.model_validate_json(json.dumps(payload["page"]))
                if key != f"{page.series_id}:{page.offset}":
                    invalid.add(parent)
                    continue
            except (KeyError, TypeError, ValueError, CatalogPreviewError):
                invalid.add(parent)
                continue
            for item in page.items:
                identity = f"{parent}:{item.id}"
                seen[identity] += 1
                if (first in removed or key in removed) and placeholder(item):
                    holds[identity] = stamp, min(expiry, anchors[parent][1])
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    values = [
        dict(
            provider_name="locg",
            cache_kind=KIND,
            cache_key=key,
            fetched_at=stamp,
            expires_at=expiry,
            request={},
            payload={},
        )
        for key, (stamp, expiry) in holds.items()
        if seen[key] == 1 and key.partition(":")[0] not in invalid
    ]
    for group in batched(values, 100):
        await db.execute(insert(Entry).values(list(group)).on_conflict_do_nothing())
