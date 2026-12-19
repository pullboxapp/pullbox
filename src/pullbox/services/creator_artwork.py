"""On-demand portraits keyed by verified provider identities, not creator names."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from pullbox.core.featured_names import resource_id
from pullbox.core.metadata_proxy import locg_enabled
from pullbox.services import cover_files, cover_resolver, creator_profiles, portrait_cache
from pullbox.services.character_lifecycle import creator_stem
from pullbox.services.cover_sources import Choice, ordered
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.provider_artwork import allowed_artwork_url

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models import CreatorProfile
    from pullbox.services.cover_sources import LocgFetch
    from pullbox.services.creator_match_rules import Person

_locks: WeakValueDictionary[tuple[object, str], asyncio.Lock] = WeakValueDictionary()


async def cached_ids(db: AsyncSession, people: Iterable[Person | CreatorProfile]) -> set[int]:
    """Check the local files in one batch; portrait serving still validates the bytes."""
    stems = {
        p.id: creator_stem(p.namespace, p.external_id)
        for p in people
        if p.namespace in ("locg", "metron")
    }
    if not stems:
        return set()
    folder = await cover_resolver.resolve_covers_dir(db) / "creators"
    return await asyncio.to_thread(
        lambda: {pid for pid, stem in stems.items() if (folder / f"{stem}.jpg").is_file()}
    )


def source(people: tuple[CreatorProfile, ...]) -> Choice | None:
    # A group has one authoritative portrait: its Metron anchor or an independent LOCG ID.
    if not people:
        return None
    person = people[0]
    key = resource_id(person.external_id)
    url = person.image_url
    if not key or not url:
        return None
    if (
        person.namespace == "locg"
        and len(key) <= 18
        and url == f"https://s3.amazonaws.com/comicgeeks/people/avatars/medium-{key}.jpg"
    ):
        return Choice("locg", key)
    if person.namespace == "metron" and allowed_artwork_url(url):
        parts = urlsplit(url)
        if (
            parts.hostname in {"static.metron.cloud", "metron.cloud"}
            and parts.path.startswith("/media/creator/")
            and not parts.query
            and not parts.fragment
        ):
            return Choice("metron_api", url)
    return None


async def portrait(
    db: AsyncSession,
    profile_id: int,
    fetch: LocgFetch | None,
    *,
    thumbnail: bool = False,
    cached_only: bool = False,
) -> bytes | None:
    if cached_only:
        # A review shows each provider's own portrait and must not start a lookup.
        from pullbox.models import CreatorProfile

        person = await db.scalar(creator_profiles.verified().where(CreatorProfile.id == profile_id))
        if not person or person.namespace not in ("metron", "locg"):
            return None
        folder = await cover_resolver.resolve_covers_dir(db) / "creators"
        stem = creator_stem(person.namespace, person.external_id)

        async def cached() -> portrait_cache.Portrait:
            reason, stamp = await asyncio.to_thread(
                cover_files.audit, folder, stem, None, None, True, portrait=True
            )
            return portrait_cache.Portrait(folder / f"{stem}.jpg", reason, stamp, ())

        return await portrait_cache.serve(db, cached, None, thumbnail)
    people = await creator_profiles.group(db, profile_id)
    if not people:
        return None
    owner = people[0]
    if owner.namespace == "metron" and not owner.checked_at and not owner.image_url:
        if not await creator_profiles.details(db, profile_id):
            return None
        people = await creator_profiles.group(db, profile_id)
    if not source(people):
        return None
    owner = people[0]
    identity = owner.id, owner.namespace, owner.external_id
    stem = creator_stem(owner.namespace, owner.external_id)

    async def resolve() -> portrait_cache.Portrait | None:
        current = await creator_profiles.group(db, profile_id)
        choice = source(current)
        if not choice:
            return None
        anchor = current[0]
        if (anchor.id, anchor.namespace, anchor.external_id) != identity:
            return None
        folder = await cover_resolver.resolve_covers_dir(db) / "creators"
        reason, stamp = await asyncio.to_thread(
            cover_files.audit, folder, stem, None, None, True, portrait=True
        )
        enabled = reason != "Ready" and (
            choice.provider != "locg" or (fetch is not None and locg_enabled())
        )
        sources = ordered([choice], await read_source_policies(db)) if enabled else ()
        return portrait_cache.Portrait(folder / f"{stem}.jpg", reason, stamp, sources)

    lock = _locks.setdefault((db.bind, stem), asyncio.Lock())
    if lock.locked():
        await db.rollback()
    async with lock:
        return await portrait_cache.serve(db, resolve, fetch, thumbnail)
