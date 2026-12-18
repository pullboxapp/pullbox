"""One provider profile per incarnation, many separately attributed appearances."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING

from sqlalchemy import delete, func, insert, or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from pullbox.core.featured_names import resource_id
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import CharacterOccurrence as Occurrence
from pullbox.models import CharacterRelation, CharacterTeam, ContentAppearance, Issue, IssueContent
from pullbox.models import LibraryCharacter as Person
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.models.metadata_identity import SeriesExternalIdentity as Parent
from pullbox.schemas.metadata_sources import CharacterRelationRead, CharacterTeamRead

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement, Select
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.schemas.metadata_sources import (
        IndexedAppearance,
        IndexedContent,
        ProviderIssueRead,
    )


@dataclass(frozen=True)
class _Member:
    key: str
    world: str
    name: str
    appearance: int | None = None
    alternate: str | None = None
    page: str | None = None
    portrait: str | None = None
    canonical: str | None = None


async def _store(
    db: AsyncSession, iid: int, source: str, external: str, parent: str, members: list[_Member]
) -> dict[tuple[str, str], int]:
    if not members:
        return {}
    namespace = "locg" if source == "locg" else MetadataSource(source).identity_namespace
    owner = (
        await db.execute(
            select(Link.id, Parent.id)
            .select_from(Issue)
            .join(Link, Link.issue_id == Issue.id)
            .join(Parent, Parent.series_id == Issue.series_id)
            .where(
                Issue.id == iid,
                Link.identity_namespace == namespace,
                Link.external_id == external,
                Link.verification_state == "verified",
                Parent.identity_namespace == namespace,
                Parent.external_id == parent,
                Parent.verification_state == "verified",
            )
        )
    ).one_or_none()
    if not owner:
        return {}
    identity, parent_id = owner
    unique: dict[tuple[str, str], _Member] = {}
    for m in members:
        if not resource_id(m.key) or not 0 < len(m.name) <= 255:
            return {}
        scope = (m.key, m.world)
        if scope not in unique or m.portrait or m.canonical:
            unique[scope] = m
    saved = set(
        (key, cid, appearance)
        for key, cid, appearance in await db.execute(
            select(
                Occurrence.occurrence_key, Occurrence.character_id, Occurrence.appearance_id
            ).where(Occurrence.identity_id == identity, Occurrence.parent_id == parent_id)
        )
    )
    # Reject partial issue rosters before creating any uncredited profiles.
    if source in ("metron_api", "comicvine_api") and any(
        (key, "") not in unique or appearance is not None for key, _, appearance in saved
    ):
        return {}
    keys: dict[tuple[str, str], int] = {}
    for chunk in batched(sorted(unique), 80):
        rows = [
            dict(
                source=source,
                external_id=m.key,
                universe_id=m.world,
                name=m.canonical or m.name,
                alternate_name=m.alternate,
                resource_url=m.page,
                image_url=m.portrait,
            )
            for m in (unique[k] for k in chunk)
        ]
        stmt = (
            sqlite_insert(Person) if db.get_bind().dialect.name == "sqlite" else pg_insert(Person)
        ).values(rows)
        index = [Person.source, Person.external_id, Person.universe_id]
        if source == "gcd_local":
            # A credited name is a useful initial display fallback, not authority
            # to replace a canonical name from a more complete snapshot.
            canonical = [k for k in chunk if unique[k].canonical]
            stmt = stmt.on_conflict_do_update(
                index_elements=index,
                set_={"name": stmt.excluded.name, "updated_at": func.now()},
                where=tuple_(Person.external_id, Person.universe_id).in_(canonical)
                & Person.name.is_distinct_from(stmt.excluded.name),
            )
        elif source == "locg":
            changes = {
                k: func.coalesce(stmt.excluded[k], getattr(Person, k))
                for k in ("name", "alternate_name", "resource_url", "image_url")
            }
            stmt = stmt.on_conflict_do_update(
                index_elements=index,
                set_={**changes, "updated_at": func.now()},
                where=or_(*(getattr(Person, k).is_distinct_from(v) for k, v in changes.items())),
            )
        else:
            stmt = stmt.on_conflict_do_nothing(index_elements=index)
        await db.execute(stmt)
        for key, world, cid in await db.execute(
            select(Person.external_id, Person.universe_id, Person.id).where(
                Person.source == source, tuple_(Person.external_id, Person.universe_id).in_(chunk)
            )
        ):
            keys[key, world] = cid
    desired = {
        (str(m.appearance) if m.appearance else m.key, keys[m.key, m.world], m.appearance)
        for m in members
    }
    if saved == desired:
        return keys
    if source in ("metron_api", "comicvine_api") and not saved.issubset(desired):
        return {}
    await db.execute(delete(Occurrence).where(Occurrence.identity_id == identity))
    await db.execute(
        insert(Occurrence),
        [
            dict(
                identity_id=identity,
                parent_id=parent_id,
                occurrence_key=k,
                character_id=cid,
                appearance_id=aid,
            )
            for k, cid, aid in sorted(desired)
        ],
    )
    return keys


async def index_stories(
    db: AsyncSession,
    iid: int,
    source: str,
    external: str,
    parent: str,
    entries: dict[int, IndexedContent],
) -> None:
    # Use the accepted rows, not an incoming partial or rejected roster.
    people = await db.scalars(
        select(ContentAppearance)
        .join(IssueContent)
        .where(
            IssueContent.issue_id == iid,
            IssueContent.source == source,
            IssueContent.issue_external_id == external,
            IssueContent.series_external_id == parent,
            ContentAppearance.kind == "characters",
        )
        .order_by(ContentAppearance.id)
        .execution_options(populate_existing=True)
    )
    members = []
    accepted: dict[int, IndexedAppearance] = {}
    incoming = {
        (aid, a.external_id): a
        for aid, e in entries.items()
        for a in e.appearances
        if a.kind == "characters"
    }
    for p in people:
        canonical = None
        if source == "gcd_local":
            item = incoming.get((p.content_id, p.external_id))
            if item and all(getattr(p, k) == v for k, v in item.model_dump().items()):
                accepted[p.id] = item
                canonical = item.canonical_name
        members.append(
            _Member(
                p.resource_external_id,
                p.universe_external_id or "",
                p.name,
                p.id,
                p.alternate_name,
                p.resource_url,
                p.image_url,
                canonical,
            )
        )
    keys = await _store(db, iid, source, external, parent, members)
    if keys and accepted:
        await _edges(db, keys, accepted)


async def _edges(
    db: AsyncSession, keys: dict[tuple[str, str], int], accepted: dict[int, IndexedAppearance]
) -> None:
    # GCD's edges refer to canonical characters, not to a target universe. Never
    # fabricate an appearance for the other end of an edge or remove one on a partial read.
    relations = {}
    teams: list[dict[str, object]] = []
    for aid, item in accepted.items():
        cid = keys[item.resource_external_id, item.universe_external_id or ""]
        for edge in item.relations:
            relations[cid, edge.relation_id] = dict(character_id=cid, **edge.model_dump())
        teams.extend(dict(appearance_id=aid, **team.model_dump()) for team in item.teams)
    for model, rows in ((CharacterRelation, list(relations.values())), (CharacterTeam, teams)):
        for chunk in batched(rows, 100):
            stmt = (
                sqlite_insert(model) if db.get_bind().dialect.name == "sqlite" else pg_insert(model)
            )
            await db.execute(stmt.values(list(chunk)).on_conflict_do_nothing())


async def relationships(db: AsyncSession, person: Person) -> dict[str, object]:
    result = dict(person.relationships or {})
    if person.source == "gcd_local":
        records = await db.scalars(
            select(CharacterRelation)
            .where(CharacterRelation.character_id == person.id)
            .order_by(CharacterRelation.relation_id)
        )
        result["characters"] = [
            CharacterRelationRead.model_validate(r).model_dump() for r in records
        ]
    return result


def issue_credits(profile: ProviderIssueRead) -> tuple[tuple[str, str], ...]:
    """Only complete, unambiguous ID/name pairs can identify issue-wide credits."""
    if (
        profile.source not in (MetadataSource.METRON_API, MetadataSource.COMICVINE_API)
        or profile.identity_namespace != profile.source.identity_namespace
    ):
        return ()
    ids = profile.resource_ids.get("characters", ())
    names = profile.list_choices.get("characters", ())
    if not ids or len(names) != len(ids) or len(set(ids)) != len(ids) or None in ids:
        return ()
    pairs = tuple(
        (key, name)
        for key, name in zip(ids, names, strict=True)
        if key and resource_id(key) and name.strip() and len(name) <= 255
    )
    return pairs if len(pairs) == len(ids) else ()


async def index_issue_cast(db: AsyncSession, iid: int, profile: ProviderIssueRead) -> None:
    pairs = issue_credits(profile)
    if not pairs:
        return
    # Metron's issue universe list is not a per-character attribution.
    await _store(
        db,
        iid,
        profile.source.value,
        profile.external_id,
        profile.series_external_id,
        [_Member(k, "", name) for k, name in pairs],
    )


def verified() -> Select[Person]:
    return (
        select(Person)
        .select_from(Person)
        .join(Occurrence, Occurrence.character_id == Person.id)
        .join(Link, Link.id == Occurrence.identity_id)
        .join(Issue, Issue.id == Link.issue_id)
        .join(Parent, Parent.id == Occurrence.parent_id)
        .where(
            Parent.series_id == Issue.series_id,
            Parent.identity_namespace == Link.identity_namespace,
            Parent.verification_state == "verified",
            Link.verification_state == "verified",
            or_(
                (Person.source == "locg") & (Link.identity_namespace == "locg"),
                (Person.source == "metron_api") & (Link.identity_namespace == "metron"),
                (Person.source == "comicvine_api") & (Link.identity_namespace == "comicvine"),
                (Person.source == "gcd_local") & (Link.identity_namespace == "gcd"),
            ),
        )
    )


def supplemental() -> ColumnElement[bool]:
    # An unclassified story is supplemental. A credit with no story is issue-wide.
    return Occurrence.appearance_id.is_not(None) & IssueContent.content_kind.is_distinct_from(
        "story"
    )


def appearances(*, include_supplemental: bool) -> Select[Person]:
    """Both directions require the same verified parent, issue and story binding."""
    query = (
        verified()
        .outerjoin(ContentAppearance, ContentAppearance.id == Occurrence.appearance_id)
        .outerjoin(IssueContent, IssueContent.id == ContentAppearance.content_id)
        .where(
            or_(
                Occurrence.appearance_id.is_(None),
                (ContentAppearance.kind == "characters")
                & (IssueContent.source == Person.source)
                & (IssueContent.issue_id == Issue.id)
                & (IssueContent.issue_external_id == Link.external_id)
                & (IssueContent.series_external_id == Parent.external_id),
            )
        )
    )
    if not include_supplemental:
        query = query.where(~supplemental())
    return query


@dataclass(frozen=True)
class CastMember:
    id: int
    source: str
    external_id: str
    name: str
    alternate_name: str | None
    universe_id: str | None
    role: str | None
    content_id: int | None
    content_kind: str | None
    portrait_url: str | None
    name_external_id: str | None
    disambiguation: str | None
    is_flashback: bool | None
    is_origin: bool | None
    is_death: bool | None
    teams: tuple[CharacterTeamRead, ...]


async def cast(
    db: AsyncSession, iid: int, *, include_supplemental: bool = False
) -> list[CastMember]:
    q = (
        appearances(include_supplemental=include_supplemental)
        .add_columns(ContentAppearance, IssueContent.content_kind)
        .where(Issue.id == iid)
        .order_by(
            Person.source, IssueContent.sequence_number, ContentAppearance.position, Person.id
        )
    )
    rows = (await db.execute(q)).all()
    teams: dict[int, list[CharacterTeamRead]] = defaultdict(list)
    for chunk in batched((a.id for p, a, _ in rows if a and p.source == "gcd_local"), 500):
        for team in await db.scalars(
            select(CharacterTeam)
            .where(CharacterTeam.appearance_id.in_(chunk))
            .order_by(CharacterTeam.id)
        ):
            teams[team.appearance_id].append(CharacterTeamRead.model_validate(team))
    return [
        CastMember(
            p.id,
            p.source,
            p.external_id,
            a.name if a else p.name,
            a.alternate_name if a else p.alternate_name,
            p.universe_id or None,
            a.role if a else None,
            a.content_id if a else None,
            kind,
            f"/api/v1/characters/{p.id}/portrait" if p.source in ("locg", "metron_api") else None,
            a.name_external_id if a else None,
            a.disambiguation if a else None,
            a.is_flashback if a else None,
            a.is_origin if a else None,
            a.is_death if a else None,
            tuple(teams[a.id]) if a else (),
        )
        for p, a, kind in rows
    ]
