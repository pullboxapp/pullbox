"""On-demand portraits keyed by verified provider identities, not creator names."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from sqlalchemy.orm import load_only

from pullbox.core.featured_names import resource_id
from pullbox.core.metadata_proxy import locg_enabled
from pullbox.models import CreatorProfile, Issue
from pullbox.models.issue import IssueStatus
from pullbox.services import cover_files, cover_resolver, creator_profiles, portrait_cache
from pullbox.services.character_lifecycle import creator_stem
from pullbox.services.cover_sources import Choice, ordered
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.provider_artwork import allowed_artwork_url

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.cover_sources import LocgFetch
    from pullbox.services.creator_match_rules import Person

_locks: WeakValueDictionary[tuple[object, str], asyncio.Lock] = WeakValueDictionary()


def lock(bind: object, stem: str) -> asyncio.Lock:
    return _locks.setdefault((bind, stem), asyncio.Lock())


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


@dataclass(frozen=True)
class Target(portrait_cache.Portrait):
    cid: int
    iid: int
    name: str
    owner: tuple[object, ...]
    skipped: bool


async def repairs(
    db: AsyncSession, sid: int, locg: bool, profile_id: int | None = None
) -> list[Target]:
    """Inspect previously requested portraits without resolving or fetching profiles."""
    folder = await cover_resolver.resolve_covers_dir(db) / "creators"
    if not await asyncio.to_thread(folder.is_dir):
        return []
    query = (
        creator_profiles.verified_credits()
        .add_columns(CreatorProfile, Issue.id, Issue.status)
        .options(
            load_only(
                CreatorProfile.name,
                CreatorProfile.namespace,
                CreatorProfile.external_id,
                CreatorProfile.created_at,
                CreatorProfile.image_url,
            )
        )
        .where(Issue.series_id == sid, CreatorProfile.namespace.in_(("locg", "metron")))
        .order_by(CreatorProfile.id, Issue.status == IssueStatus.SKIPPED, Issue.id)
    )
    if profile_id is not None:
        query = query.where(CreatorProfile.id == profile_id)
    rows = await db.execute(query)
    people: dict[int, tuple[CreatorProfile, int, bool, tuple[object, ...]]] = {}
    for credit, person, iid, status in rows:
        owner = (person.created_at, credit.identity_id, credit.parent_id, credit.edition_event_id)
        people.setdefault(person.id, (person, iid, status == IssueStatus.SKIPPED, owner))
    policies = await read_source_policies(db)

    def inspect() -> list[Target]:
        targets = []
        for person, iid, skipped, owner in people.values():
            stem = creator_stem(person.namespace, person.external_id)
            path = folder / f"{stem}.jpg"
            if not (path.is_file() or (folder / "thumbnails" / path.name).is_file()):
                continue
            reason, stamp = cover_files.audit(folder, stem, None, None, True, portrait=True)
            choice = source((person,))
            sources: tuple[Choice, ...] = ()
            if choice and (choice.provider != "locg" or (locg and locg_enabled())):
                sources = ordered([choice], policies)
            targets.append(
                Target(path, reason, stamp, sources, person.id, iid, person.name, owner, skipped)
            )
        return targets

    return await asyncio.to_thread(inspect)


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

    guard = lock(db.bind, stem)
    if guard.locked():
        await db.rollback()
    async with guard:
        return await portrait_cache.serve(db, resolve, fetch, thumbnail)
