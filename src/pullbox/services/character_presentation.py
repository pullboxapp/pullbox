"""Local presentation of confirmed character identities, separate from credited roles."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TypedDict

from sqlalchemy import and_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from pullbox.models import ContentAppearance, LibraryCharacter
from pullbox.schemas.metadata_sources import MetadataDomain, SourcePolicyRead
from pullbox.services import character_registry
from pullbox.services.character_artwork import portrait_sources
from pullbox.services.character_links import CharacterRef, ProfileGroup, profile_groups
from pullbox.services.character_match_rules import profile_universes
from pullbox.services.character_registry import CastMember
from pullbox.services.cover_sources import ordered
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.relationship_projection import character_memberships


class Presentation(TypedDict):
    name: str
    alternate_name: str | None
    description: str | None
    portrait_url: str | None
    field_sources: dict[str, str]


class ModalProfile(Presentation):
    aliases: list[str]
    universes: list[str]


def _labels(values: Iterable[str], *exclude: str | None) -> list[str]:
    seen = {v.strip().casefold() for v in exclude if v}
    labels = []
    for value in values:
        label = value.strip()
        if label and label.casefold() not in seen:
            labels.append(label)
            seen.add(label.casefold())
    return labels


async def universe_names(db: AsyncSession, people: list[LibraryCharacter]) -> dict[int, list[str]]:
    # An issue may span several universes. Only use one attributed to this incarnation.
    names: dict[int, list[str]] = defaultdict(list)
    scoped = [p.id for p in people if p.universe_id]
    if scoped:
        world = aliased(ContentAppearance)
        query = (
            character_registry.appearances(include_supplemental=False)
            .join(
                world,
                and_(
                    world.content_id == ContentAppearance.content_id,
                    world.kind == "universes",
                    world.resource_external_id == LibraryCharacter.universe_id,
                ),
            )
            .where(LibraryCharacter.id.in_(scoped))
            .with_only_columns(LibraryCharacter.id, world.name)
            .distinct()
            .order_by(LibraryCharacter.id, world.name)
        )
        for cid, name in await db.execute(query):
            names[cid].append(name)
    for person in people:
        names[person.id].extend(name for _, name in profile_universes(person))
    return names


async def _universes(db: AsyncSession, people: list[LibraryCharacter]) -> list[str]:
    names = await universe_names(db, people)
    return _labels(name for person in people for name in names[person.id])


@dataclass(frozen=True)
class CastEntry:
    id: int
    source: str
    external_id: str
    universe_id: str | None
    name: str
    alternate_name: str | None
    description: str | None
    portrait_url: str | None
    field_sources: dict[str, str]
    identities: tuple[CharacterRef, ...]
    roles: tuple[str, ...]
    credits: tuple[CastMember, ...]


class Preferences:
    def __init__(self, policies: list[SourcePolicyRead]) -> None:
        self.policies = policies
        self.ranks = {
            p.source.value: p.domain_priorities.get(MetadataDomain.CORE, p.priority)
            for p in policies
            if p.enabled
        }
        locg = next((p.locg_priority for p in policies if p.locg_priority), None)
        self.ranks["locg"] = locg.rank(MetadataDomain.CORE) if locg else 1001

    def rank(self, person: LibraryCharacter) -> tuple[int, str, int]:
        return self.ranks.get(person.source, 1002), person.source, person.id

    async def modal_profile(self, db: AsyncSession, group: ProfileGroup) -> ModalProfile:
        display = self.display(group)
        people = sorted(group, key=self.rank)
        return ModalProfile(
            **display,
            aliases=_labels(
                (alias for person in people for alias in person.aliases or ()),
                display["name"],
                display["alternate_name"],
            ),
            universes=await _universes(db, people),
        )

    def display(self, group: ProfileGroup) -> Presentation:
        people = sorted(group, key=self.rank)
        sources = {"name": people[0].source}

        def text(field: str) -> str | None:
            for p in people:
                value = getattr(p, field)
                if isinstance(value, str) and value.strip():
                    sources[field] = p.source
                    return value
            return None

        # Return only a local URL for a known portrait. Do not hydrate a cast
        # member's Metron profile just to discover whether an image exists.
        portraits = {choice: p for p in people for choice in portrait_sources(p, locg=True)}
        artwork = ordered(list(portraits), self.policies)
        portrait = None
        if artwork:
            owner = portraits[artwork[0]]
            sources["portrait_url"] = owner.source
            portrait = f"/api/v1/characters/{owner.id}/portrait"
        return Presentation(
            name=people[0].name,
            alternate_name=text("alternate_name"),
            description=text("description"),
            portrait_url=portrait,
            field_sources=sources,
        )


@dataclass(frozen=True)
class CharacterChip:
    name: str
    id: int | None
    additional: bool = False
    context: str = ""
    review_id: int | None = None
    state: str = ""


async def library_cast(db: AsyncSession, iid: int) -> list[CharacterChip]:
    casts, groups = await character_memberships(db, [iid])
    cast = casts[iid]
    entries = []
    for name, pid in cast.saved:
        member = cast.members[name]
        review = (
            not member.resource
            and not cast.policy.unreadable
            and (pid is None or member.state != "pending")
        )
        entries.append(
            CharacterChip(name, pid, review_id=member.id if review else None, state=member.state)
        )
    pending = cast.evidence - cast.linked
    if pending:
        prefs = Preferences(await read_source_policies(db))
        for pid in sorted(pending):
            primary = min(groups[pid], key=prefs.rank)
            context = primary.alternate_name or f"{primary.source} #{primary.external_id}"
            entries.append(CharacterChip(primary.name, pid, True, context))
    return entries


async def issue_cast(
    db: AsyncSession, iid: int, *, include_supplemental: bool = False
) -> list[CastEntry]:
    credits = await character_registry.cast(db, iid, include_supplemental=include_supplemental)
    if not credits:
        return []
    groups = await profile_groups(db, {c.id for c in credits})
    prefs = Preferences(await read_source_policies(db))
    buckets: dict[int, list[CastMember]] = defaultdict(list)
    for credit in credits:
        if group := groups.get(credit.id):
            buckets[group[0].id].append(credit)

    entries = []
    for rows in buckets.values():
        group = groups[rows[0].id]
        credited = {c.id for c in rows}
        # A linked profile can supply a missing description or portrait, but
        # only an actual credit can represent this character on this issue.
        primary = min((p for p in group if p.id in credited), key=prefs.rank)
        entries.append(
            CastEntry(
                id=primary.id,
                source=primary.source,
                external_id=primary.external_id,
                universe_id=primary.universe_id or None,
                **prefs.display(group),
                identities=tuple(CharacterRef.of(p) for p in sorted(group, key=prefs.rank)),
                roles=tuple(dict.fromkeys(c.role for c in rows if c.role)),
                credits=tuple(rows),
            )
        )
    return entries
