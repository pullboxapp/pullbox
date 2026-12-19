"""Independent character and creator checks, without names or provider responses."""

import hashlib
from collections.abc import Iterable
from datetime import UTC, datetime
from itertools import batched

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.schemas.metadata_sources import SourceStatus

_KIND = "character-check-v1"
_CREATOR_KIND = "creator-check-v1"
_GCD = "gcd_local"


def _key(link_id: int) -> str:
    # Replace the previous check rather than accumulating one per dump or revision.
    return hashlib.sha256(f"gcd-character:{link_id}".encode()).hexdigest()


async def forget(db: AsyncSession, links: Iterable[int]) -> None:
    for group in batched(links, 400):
        await db.execute(
            delete(Entry).where(
                Entry.provider_name == _GCD,
                Entry.cache_kind.in_((_KIND, _CREATOR_KIND)),
                Entry.cache_key.in_([_key(link) for link in group]),
            )
        )


async def completed(
    db: AsyncSession, proofs: dict[int, str], *, creators: bool = False
) -> dict[int, SourceStatus]:
    if not proofs:
        return {}
    keys = {_key(link): link for link in proofs}
    now = datetime.now(UTC)
    records = await db.execute(
        select(Entry.cache_key, Entry.request, Entry.payload).where(
            Entry.provider_name == _GCD,
            Entry.cache_kind == (_CREATOR_KIND if creators else _KIND),
            Entry.cache_key.in_(keys),
            Entry.fetched_at <= now,
            Entry.expires_at > now,
        )
    )
    result = {}
    for key, request, payload in records:
        link = keys[key]
        if request != {"proof": proofs[link]}:
            continue
        for status in (SourceStatus.EMPTY, SourceStatus.NOT_FOUND):
            if payload == {"status": status.value}:
                result[link] = status
    return result


async def remember(
    db: AsyncSession, link: int, proof: str, status: SourceStatus, *, creators: bool = False
) -> None:
    if not proof or status not in (SourceStatus.EMPTY, SourceStatus.NOT_FOUND):
        raise ValueError("Only verified local misses can be recorded")
    now = datetime.now(UTC)
    # Unlike online responses, a validated SQLite snapshot cannot gain new credits
    # over time. The catalog checksum and the verified link revisions expire proof.
    fields = dict(
        request={"proof": proof},
        payload={"status": status.value},
        fetched_at=now,
        expires_at=datetime.max.replace(tzinfo=UTC),
        updated_at=now,
    )
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    stmt = insert(Entry).values(
        provider_name=_GCD,
        cache_kind=_CREATOR_KIND if creators else _KIND,
        cache_key=_key(link),
        **fields,
    )
    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=[Entry.provider_name, Entry.cache_kind, Entry.cache_key], set_=fields
        )
    )
