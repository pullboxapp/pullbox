"""Permanent, library-wide portraits. Never fetch by name or an unbound provider ID."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from pullbox.core.metadata_proxy import locg_enabled
from pullbox.models import Issue, LibraryCharacter
from pullbox.services import (
    character_profiles,
    character_registry,
    cover_files,
    cover_resolver,
    portrait_cache,
)
from pullbox.services.character_lifecycle import portrait_stem
from pullbox.services.cover_sources import Choice, ordered
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.provider_artwork import allowed_artwork_url

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.schemas.metadata_sources import SourcePolicyRead
    from pullbox.services.cover_sources import LocgFetch

# Existing queue keys for variant listings occupy the negative signed ID range.
PORTRAIT_BASE = -(1 << 63)
_locks: WeakValueDictionary[tuple[object, int], asyncio.Lock] = WeakValueDictionary()


def lock(bind: object, cid: int) -> asyncio.Lock:
    return _locks.setdefault((bind, cid), asyncio.Lock())


@dataclass(frozen=True)
class Target(portrait_cache.Portrait):
    cid: int
    iid: int
    name: str


def portrait_sources(person: LibraryCharacter, locg: bool) -> list[Choice]:
    url = person.image_url
    if not url:
        return []
    if (
        person.source == "locg"
        and locg
        and locg_enabled()
        and url
        == f"https://s3.amazonaws.com/comicgeeks/characters/avatars/medium-{person.external_id}.jpg"
    ):
        return [Choice("locg", person.external_id)]
    if (
        person.source == "metron_api"
        and allowed_artwork_url(url)
        and urlsplit(url).hostname in {"metron.cloud", "static.metron.cloud"}
        and urlsplit(url).path.startswith("/media/character/")
    ):
        return [Choice("metron_api", url)]
    return []


def _inspect(
    folder: Path,
    person: LibraryCharacter,
    iid: int,
    policies: list[SourcePolicyRead],
    locg: bool,
    requested_only: bool,
) -> Target | None:
    stem = portrait_stem(person.source, person.external_id, person.universe_id)
    path = folder / f"{stem}.jpg"
    if requested_only and not (path.is_file() or (folder / "thumbnails" / path.name).is_file()):
        return None
    reason, stamp = cover_files.audit(folder, stem, None, None, True, portrait=True)
    return Target(
        path,
        reason,
        stamp,
        ordered(portrait_sources(person, locg), policies),
        person.id,
        iid,
        person.name,
    )


async def repairs(db: AsyncSession, sid: int, locg: bool, cid: int | None = None) -> list[Target]:
    folder = await cover_resolver.resolve_covers_dir(db) / "characters"
    if not await asyncio.to_thread(folder.is_dir):
        return []
    q = (
        character_registry.verified()
        .add_columns(Issue.id)
        .where(Issue.series_id == sid, LibraryCharacter.source.in_(("locg", "metron_api")))
    )
    if cid is not None:
        q = q.where(LibraryCharacter.id == cid)
    rows = await db.execute(q.order_by(LibraryCharacter.id, Issue.id))
    people: dict[int, tuple[LibraryCharacter, int]] = {}
    for p, iid in rows:
        people.setdefault(p.id, (p, iid))
    policies = await read_source_policies(db)

    def inspect() -> list[Target]:
        return [
            t for p, iid in people.values() if (t := _inspect(folder, p, iid, policies, locg, True))
        ]

    return await asyncio.to_thread(inspect)


async def _target(db: AsyncSession, cid: int, enabled: bool) -> Target | None:
    person = await db.scalar(
        character_registry.verified()
        .where(LibraryCharacter.id == cid)
        .execution_options(populate_existing=True)
    )
    if not person or person.source not in ("locg", "metron_api"):
        return None
    folder = await cover_resolver.resolve_covers_dir(db) / "characters"
    policies = await read_source_policies(db)
    return await asyncio.to_thread(_inspect, folder, person, 0, policies, enabled, False)


async def portrait(
    db: AsyncSession, cid: int, fetch: LocgFetch | None, *, thumbnail: bool = False
) -> bytes | None:
    async with lock(db.bind, cid):
        try:
            if not await character_profiles.details(db, cid):
                return None
        except (OSError, ValueError):
            return None
        return await portrait_cache.serve(
            db, lambda: _target(db, cid, fetch is not None), fetch, thumbnail
        )
