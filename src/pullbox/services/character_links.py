"""Resolve explicit Metron character IDs against the current verified library."""

from dataclasses import dataclass

from sqlalchemy import func, or_, select, tuple_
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


async def identity_links(db: AsyncSession, cid: int) -> list[IdentityLink]:
    """Return one unambiguous Metron group, never a traversal of aliases or names."""
    profile = aliased(Person)
    # Probe the occurrence index for each candidate, not the entire library cast.
    active = (
        appearances(include_supplemental=True)
        .where(Person.id == profile.id)
        .correlate(profile)
        .exists()
    )
    people = select(profile).where(active).execution_options(populate_existing=True)
    requested = await db.scalar(people.where(profile.id == cid))
    if not requested or requested.source == "locg":
        return []

    checked = people.where(profile.source == "metron_api", profile.checked_at.is_not(None))
    if requested.source == "metron_api":
        anchor = requested
    else:
        field = _FIELDS.get(requested.source)
        if not field:
            return []
        matches = await db.scalars(
            checked.where(profile.relationships[field].as_string() == requested.external_id).limit(
                2
            )
        )
        candidates = matches.all()
        if len(candidates) != 1:
            return []
        anchor = candidates[0]

    claims = _claims(anchor)
    if not claims:
        return []
    # Quarantine just the disputed provider if another verified Metron character
    # points at it. The other ID, if present, has independent evidence.
    assertions = [
        profile.relationships[_FIELDS[source]].as_string() == key for source, key in claims.items()
    ]
    counts = [func.count().filter(condition) for condition in assertions]
    owners = (await db.execute(checked.where(or_(*assertions)).with_only_columns(*counts))).one()
    claims = {src: key for (src, key), n in zip(claims.items(), owners, strict=True) if n == 1}
    if not claims:
        return []
    # A canonical GCD ID is not a credited-name ID and cannot choose between
    # multiple incarnations. Check uniqueness before loading any target profile.
    unique = (
        select(func.min(profile.id))
        .where(
            active,
            tuple_(profile.source, profile.external_id).in_(list(claims.items())),
        )
        .group_by(profile.source, profile.external_id)
        .having(func.count() == 1)
    )
    targets = (
        await db.scalars(
            select(Person)
            .where(Person.id.in_(unique))
            .order_by(Person.source)
            .execution_options(populate_existing=True)
        )
    ).all()
    if anchor.id != cid and not any(target.id == cid for target in targets):
        return []
    return [
        IdentityLink(CharacterRef.of(anchor), _FIELDS[target.source], CharacterRef.of(target))
        for target in targets
    ]
