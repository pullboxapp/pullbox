"""One provider profile per incarnation, many separately attributed appearances."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING

from sqlalchemy import delete, func, insert, or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from pullbox.core.featured_names import resource_id
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import CharacterOccurrence as Occurrence
from pullbox.models import ContentAppearance, Issue, IssueContent
from pullbox.models import LibraryCharacter as Person
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.models.metadata_identity import SeriesExternalIdentity as Parent

if TYPE_CHECKING:
    from sqlalchemy import Select
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.schemas.metadata_sources import ProviderIssueRead


@dataclass(frozen=True)
class _Member:
    key: str
    world: str
    name: str
    appearance: int | None = None
    alternate: str | None = None
    page: str | None = None
    portrait: str | None = None


async def _store(
    db: AsyncSession, iid: int, source: str, external: str, parent: str, members: list[_Member]
) -> None:
    if not members:
        return
    namespace = "metron" if source == "metron_api" else "locg"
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
        return
    identity, parent_id = owner
    # A partial response cannot retire an already verified member.
    unique: dict[tuple[str, str], _Member] = {}
    for m in members:
        if not resource_id(m.key) or not 0 < len(m.name) <= 255:
            return
        scope = (m.key, m.world)
        if scope not in unique or m.portrait:
            unique[scope] = m
    keys: dict[tuple[str, str], int] = {}
    for chunk in batched(sorted(unique), 80):
        rows = [
            dict(
                source=source,
                external_id=m.key,
                universe_id=m.world,
                name=m.name,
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
        if source == "locg":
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
    saved = set(
        (key, cid, appearance)
        for key, cid, appearance in await db.execute(
            select(
                Occurrence.occurrence_key, Occurrence.character_id, Occurrence.appearance_id
            ).where(Occurrence.identity_id == identity, Occurrence.parent_id == parent_id)
        )
    )
    if saved == desired or (source == "metron_api" and not saved.issubset(desired)):
        return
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


async def index_locg(db: AsyncSession, iid: int, external: str, parent: str) -> None:
    # Use the accepted rows, not an incoming partial or rejected roster.
    people = await db.scalars(
        select(ContentAppearance)
        .join(IssueContent)
        .where(
            IssueContent.issue_id == iid,
            IssueContent.source == "locg",
            IssueContent.issue_external_id == external,
            IssueContent.series_external_id == parent,
            ContentAppearance.kind == "characters",
        )
        .order_by(ContentAppearance.id)
        .execution_options(populate_existing=True)
    )
    await _store(
        db,
        iid,
        "locg",
        external,
        parent,
        [
            _Member(
                p.resource_external_id,
                p.universe_external_id or "",
                p.name,
                p.id,
                p.alternate_name,
                p.resource_url,
                p.image_url,
            )
            for p in people
        ],
    )


async def index_metron(db: AsyncSession, iid: int, profile: ProviderIssueRead) -> None:
    if profile.source != MetadataSource.METRON_API:
        return
    ids = profile.resource_ids.get("characters", ())
    names = profile.list_choices.get("characters", ())
    if not ids or len(names) != len(ids) or len(set(ids)) != len(ids) or None in ids:
        return
    # Metron's issue universe list is not a per-character attribution.
    await _store(
        db,
        iid,
        "metron_api",
        profile.external_id,
        profile.series_external_id,
        [_Member(k, "", name) for k, name in zip(ids, names, strict=True) if k],
    )


def verified() -> Select[Person]:
    return (
        select(Person)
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
            ),
        )
    )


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
    portrait_url: str


async def cast(
    db: AsyncSession, iid: int, *, include_supplemental: bool = False
) -> list[CastMember]:
    q = (
        verified()
        .add_columns(ContentAppearance, IssueContent.content_kind)
        .outerjoin(ContentAppearance, ContentAppearance.id == Occurrence.appearance_id)
        .outerjoin(IssueContent, IssueContent.id == ContentAppearance.content_id)
        .where(Issue.id == iid)
        .order_by(
            Person.source, IssueContent.sequence_number, ContentAppearance.position, Person.id
        )
    )
    if not include_supplemental:
        q = q.where(or_(Occurrence.appearance_id.is_(None), IssueContent.content_kind == "story"))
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
            f"/api/v1/characters/{p.id}/portrait",
        )
        for p, a, kind in await db.execute(q)
    ]
