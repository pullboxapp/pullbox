"""Cache one verified character at a time for manual and queued lookups."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import CharacterOccurrence, Issue, LibraryCharacter
from pullbox.providers.metadata.metron import MetronSource
from pullbox.schemas.metadata_sources import (
    CharacterProfile,
    MetadataFetch,
    SourceCapability,
    SourceStatus,
)
from pullbox.services.character_lifecycle import retire_portraits
from pullbox.services.character_registry import verified
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_source_reads import _read
from pullbox.services.metadata_sources import load_source_runtime

if TYPE_CHECKING:
    from sqlalchemy import Select
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.metadata_discovery import MetadataSourceAdapter

_METRON = MetadataSource.METRON_API
_locks: WeakValueDictionary[tuple[object, int], asyncio.Lock] = WeakValueDictionary()


async def metron_registry(db: AsyncSession) -> MetadataSourceRegistry:
    return MetadataSourceRegistry(
        await load_source_runtime(db, gcd_api_enabled=False, sources=frozenset({_METRON}))
    )


async def load_metron(db: AsyncSession, key: str) -> CharacterProfile | None:
    return (await _fetch_metron(db, key)).data


async def _fetch_metron(
    db: AsyncSession, key: str, expected_revision: int | None = None
) -> MetadataFetch[CharacterProfile]:
    reader = await metron_registry(db)
    if reader.source_availability(_METRON, SourceCapability.ISSUE_DETAILS) is not None:
        return MetadataFetch(status=SourceStatus.DISABLED)
    revision = reader.runtime[_METRON].policy.revision
    if expected_revision is not None and expected_revision != revision:
        return MetadataFetch(status=SourceStatus.DISABLED)
    await db.rollback()

    async def read(
        adapter: MetadataSourceAdapter, _validator: str | None
    ) -> MetadataFetch[CharacterProfile]:
        if not isinstance(adapter, MetronSource):
            raise ValueError("No Metron character reader")
        return await adapter.character(key)

    def validate(item: CharacterProfile) -> None:
        if item.external_id != key:
            raise ValueError("Wrong Metron character")

    result = await _read(reader, _METRON, SourceCapability.ISSUE_DETAILS, read, validate, None)
    current = await metron_registry(db)
    if (
        current.source_availability(_METRON, SourceCapability.ISSUE_DETAILS) is not None
        or current.runtime[_METRON].policy.revision != revision
    ):
        return MetadataFetch(status=SourceStatus.DISABLED)
    return result


def metron_cast(series_id: int | None) -> Select[LibraryCharacter]:
    """Metron credits are issue-wide and reference a single, unscoped provider ID."""
    # Metron always has a real parent. PostgreSQL requires an inner join to lock it.
    query = verified(require_series=True).where(
        LibraryCharacter.source == _METRON.value,
        LibraryCharacter.universe_id == "",
        CharacterOccurrence.appearance_id.is_(None),
    )
    return query.where(Issue.series_id == series_id) if series_id is not None else query


async def _store(db: AsyncSession, person: LibraryCharacter, data: CharacterProfile) -> None:
    if person.image_url and person.image_url != data.image_url:
        await retire_portraits(db, [(person.source, person.external_id, person.universe_id)])
    person.name = data.name
    person.resource_url = data.resource_url
    person.image_url = data.image_url
    person.description = data.description
    person.aliases = data.aliases
    person.relationships = data.relationships
    person.checked_at = datetime.now(UTC)
    await db.flush()
    db.expunge(person)
    await db.commit()


async def enrich_profile(
    db: AsyncSession,
    cid: int,
    key: str,
    series_id: int | None,
    revision: int,
    *,
    expected_checked_at: str | None = None,
) -> SourceStatus:
    """A queued target must still belong to the reviewed cast on both sides of I/O."""
    async with _locks.setdefault((db.bind, cid), asyncio.Lock()):
        query = (
            metron_cast(series_id)
            .where(LibraryCharacter.id == cid, LibraryCharacter.external_id == key)
            .limit(1)
            .execution_options(populate_existing=True)
        )
        person = await db.scalar(query)
        if not person:
            return SourceStatus.NOT_QUERIED
        if (person.checked_at.isoformat() if person.checked_at else None) != expected_checked_at:
            return SourceStatus.NOT_MODIFIED
        result = await _fetch_metron(db, key, revision)
        if result.status != SourceStatus.OK:
            return result.status
        if not result.data or result.data.external_id != key:
            return SourceStatus.INCOMPATIBLE_RESPONSE
        person = await db.scalar(query.with_for_update())
        if not person:
            return SourceStatus.NOT_QUERIED
        if (person.checked_at.isoformat() if person.checked_at else None) != expected_checked_at:
            return SourceStatus.NOT_MODIFIED
        await _store(db, person, result.data)
        return SourceStatus.OK


async def details(db: AsyncSession, cid: int) -> LibraryCharacter | None:
    """Resolve a profile for a read-only request, committing a cache miss before unlocking."""
    async with _locks.setdefault((db.bind, cid), asyncio.Lock()):
        query = (
            verified()
            .where(LibraryCharacter.id == cid)
            .limit(1)
            .execution_options(populate_existing=True)
        )
        person = await db.scalar(query)
        if not person or person.source != "metron_api" or person.checked_at:
            return person
        key = person.external_id
        data = await load_metron(db, key)
        if not data or data.external_id != key:
            return None
        person = await db.scalar(
            metron_cast(None)
            .where(LibraryCharacter.id == cid)
            .limit(1)
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        if not person or person.source != "metron_api" or person.external_id != key:
            return None
        if not person.checked_at:
            await _store(db, person, data)
        return person
