"""Resolve explicit Metron character IDs against the current verified library."""

from collections import defaultdict
from dataclasses import dataclass
from itertools import batched

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from pullbox.core.featured_names import resource_id
from pullbox.models import LibraryCharacter as Person
from pullbox.services.character_registry import appearances

_FIELDS = {"comicvine_api": "cv_id", "gcd_local": "gcd_id"}


@dataclass(frozen=True)
class CharacterRef:
    id: int
    source: str
    external_id: str
    name: str
    universe_id: str | None

    @classmethod
    def of(cls, person: Person) -> "CharacterRef":
        return cls(
            person.id, person.source, person.external_id, person.name, person.universe_id or None
        )


@dataclass(frozen=True)
class IdentityLink:
    metron: CharacterRef
    field: str
    target: CharacterRef


def _claims(person: Person) -> dict[str, str]:
    if (
        person.source != "metron_api"
        or not person.checked_at
        or not isinstance(person.relationships, dict)
    ):
        return {}
    # Only the normalized top-level IDs on a checked profile are assertions.
    return {
        source: key
        for source, field in _FIELDS.items()
        if isinstance((key := person.relationships.get(field)), str) and resource_id(key)
    }


type ProfileGroup = tuple[Person, ...]


async def profile_groups(db: AsyncSession, ids: set[int]) -> dict[int, ProfileGroup]:
    """Resolve in batches, retaining singletons and checking ambiguity library-wide."""
    result: dict[int, ProfileGroup] = {}
    for chunk in batched(sorted(ids), 150):
        result.update(await _resolve(db, chunk))
    return result


async def _resolve(db: AsyncSession, ids: tuple[int, ...]) -> dict[int, ProfileGroup]:
    profile = aliased(Person)
    active = (
        appearances(include_supplemental=True)
        .where(Person.id == profile.id)
        .correlate(profile)
        .exists()
    )
    people = select(profile).where(active).execution_options(populate_existing=True)
    requested = (await db.scalars(people.where(profile.id.in_(ids)))).all()
    result: dict[int, ProfileGroup] = {p.id: (p,) for p in requested}
    anchors = {p.id: p for p in requested if _claims(p)}
    checked = people.where(profile.source == "metron_api", profile.checked_at.is_not(None))

    # A target alone can be credited on this issue. Find its unique Metron
    # owner even if the owner only appears elsewhere in the library.
    reverse = []
    for source, field in _FIELDS.items():
        keys = [p.external_id for p in requested if p.source == source]
        if keys:
            key = profile.relationships[field].as_string()
            owners = (
                checked.with_only_columns(func.min(profile.id))
                .where(key.in_(keys))
                .group_by(key)
                .having(func.count() == 1)
            )
            reverse.append(profile.id.in_(owners))
    if reverse:
        for person in await db.scalars(checked.where(or_(*reverse))):
            anchors[person.id] = person
    if not anchors:
        return result

    by_anchor: dict[int, list[Person]] = defaultdict(list)
    for source, field in _FIELDS.items():
        claims = {p.id: _claims(p)[source] for p in anchors.values() if source in _claims(p)}
        if not claims:
            continue
        # Check both directions independently. A disputed CV claim must not
        # suppress a sound GCD link, or choose between universe incarnations.
        key = profile.relationships[field].as_string()
        unique_owners = (
            checked.with_only_columns(key, func.min(profile.id))
            .where(key.in_(set(claims.values())))
            .group_by(key)
            .having(func.count() == 1)
        )
        owners_by_key = {
            k: cid for k, cid in await db.execute(unique_owners) if claims.get(cid) == k
        }
        if not owners_by_key:
            continue
        unique = (
            select(func.min(profile.id))
            .where(active, profile.source == source, profile.external_id.in_(list(owners_by_key)))
            .group_by(profile.external_id)
            .having(func.count() == 1)
        )
        targets = await db.scalars(
            select(Person).where(Person.id.in_(unique)).execution_options(populate_existing=True)
        )
        for target in targets:
            by_anchor[owners_by_key[target.external_id]].append(target)

    for cid, targets_for_anchor in by_anchor.items():
        group = (anchors[cid], *targets_for_anchor)
        for person in group:
            if person.id in result:
                result[person.id] = group
    return result


def links_for(group: ProfileGroup) -> list[IdentityLink]:
    return [
        IdentityLink(CharacterRef.of(group[0]), _FIELDS[target.source], CharacterRef.of(target))
        for target in group[1:]
    ]


async def identity_links(db: AsyncSession, cid: int) -> list[IdentityLink]:
    """Return one unambiguous Metron group, never a traversal of aliases or names."""
    groups = await profile_groups(db, {cid})
    return links_for(groups.get(cid, ()))
