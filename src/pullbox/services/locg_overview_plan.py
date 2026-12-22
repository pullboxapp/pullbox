"""Group missing Overview observations by verified LOCG parent, not book title."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256

from pydantic import BaseModel, Field, TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import Issue, LocgEditionParent, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.metadata_identity import SeriesProviderObservation as Observation
from pullbox.providers.metadata.locg import SeriesHit
from pullbox.services import locg_edition_parents as parents
from pullbox.services import locg_series_editor as editor
from pullbox.services.editor_observations import store_series
from pullbox.services.locg_editions import LOCG, VERIFIED, Edition, linked_edition

Profile = tuple[datetime, SeriesHit]


class Target(BaseModel, frozen=True):
    series: int
    identity: int
    revision: int
    event: int | None = None


class Batch(BaseModel, frozen=True):
    parent: str = Field(pattern=r"^[1-9][0-9]{0,18}$")
    slug: str | None = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,199}$")
    targets: tuple[Target, ...]


@dataclass
class Plan:
    pending: list[Batch] = field(default_factory=list)
    unresolved: list[int] = field(default_factory=list)
    titles: dict[int, str] = field(default_factory=dict)
    retained: int = 0
    requests: int = 0

    @property
    def token(self) -> str:
        return sha256(TypeAdapter(list[Batch]).dump_json(self.pending)).hexdigest()


@dataclass
class Group:
    missing: dict[Target, Edition | None] = field(default_factory=dict)
    slugs: set[str] = field(default_factory=set)
    direct: Profile | None = None
    partial: Profile | None = None
    retained: int = 0

    def cached(self, targets: tuple[Target, ...]) -> Profile | None:
        # An edition only retains the four safe parent fields, not the full series.
        return self.direct or (self.partial if all(t.event is not None for t in targets) else None)


async def _groups(
    db: AsyncSession, titles: dict[int, str], parent: str | None = None
) -> dict[str, Group]:
    now = datetime.now(UTC)
    groups: dict[str, Group] = {}
    link = SeriesExternalIdentity
    direct = (
        select(link, Series.title, Observation)
        .join(Series, Series.id == link.series_id)
        .outerjoin(Observation, Observation.identity_id == link.id)
        .where(link.identity_namespace == LOCG, link.verification_state == VERIFIED)
    )
    books = (
        select(Issue.series_id, Series.title)
        .join(Series, Series.id == Issue.series_id)
        .join(IssueExternalIdentity, IssueExternalIdentity.issue_id == Issue.id)
        .join(LocgEditionParent, LocgEditionParent.issue_identity_id == IssueExternalIdentity.id)
    )
    if parent:
        direct = direct.where(link.external_id == parent)
        books = books.where(LocgEditionParent.parent_external_id == parent)
    for row, title, saved in await db.execute(direct.order_by(link.series_id)):
        sid = row.series_id
        titles[sid] = title
        group = groups.setdefault(row.external_id, Group())
        ctx = editor.series_context(
            sid, row.external_id, row.resource_url, row.revision, saved, now
        )
        if ctx.slug:
            group.slugs.add(ctx.slug)
        if ctx.cached or ctx.expired:
            group.retained += 1
            group.direct = ctx.cached
        else:
            group.missing[Target(series=sid, identity=row.id, revision=row.revision)] = None
    for sid, title in await db.execute(books.distinct().order_by(Issue.series_id)):
        edition = await linked_edition(db, sid)
        if not edition or (parent and edition.parent_id != parent):
            continue
        proof = await parents._read(db, edition)
        if not proof:
            continue
        titles[sid] = title
        group = groups.setdefault(edition.parent_id, Group())
        context = parents.edition_context(proof, now)
        if context.slug:
            group.slugs.add(context.slug)
        if context.cached or context.expired:
            group.retained += 1
            if context.cached and (not group.partial or group.partial[0] < context.cached[0]):
                group.partial = context.cached
        else:
            group.missing[
                Target(
                    series=sid,
                    identity=edition.identity_id,
                    revision=edition.revision,
                    event=edition.event_id,
                )
            ] = edition
    return groups


async def plan(db: AsyncSession) -> Plan:
    preview = Plan()
    groups = await _groups(db, preview.titles)
    addresses = None
    for parent, group in sorted(groups.items()):
        preview.retained += group.retained
        targets = tuple(group.missing)
        if not targets:
            continue
        cached = group.cached(targets)
        slug = None
        if not cached and len(group.slugs) == 1:
            slug = next(iter(group.slugs))
        elif not cached and not group.slugs:
            if addresses is None:
                addresses = await parents._addresses(db)
            slug = addresses.get(parent)
        if (
            not (slug or cached)
            or not parent.isascii()
            or not parent.isdecimal()
            or not 0 < int(parent) < 2**63
            or parent.startswith("0")
        ):
            preview.unresolved.extend(t.series for t in targets)
            continue
        preview.pending.append(Batch(parent=parent, slug=slug, targets=targets))
        preview.requests += int(not cached)
    preview.pending.sort(key=lambda batch: batch.slug is not None)
    return preview


async def current(db: AsyncSession, batch: Batch) -> Group:
    group = (await _groups(db, {}, batch.parent)).get(batch.parent, Group())
    if batch.slug and group.slugs and group.slugs != {batch.slug}:
        return Group()
    group.missing = {t: group.missing[t] for t in batch.targets if t in group.missing}
    return group


async def save(db: AsyncSession, batch: Batch, profile: Profile) -> int:
    checked, hit = profile
    if (
        str(hit.id) != batch.parent
        or not hit.overview
        or len(hit.title) > 500
        or len(hit.publisher or "") > 255
    ):
        return 0
    await db.execute(
        select(Series.id)
        .where(Series.id.in_([t.series for t in batch.targets]))
        .order_by(Series.id)
        .with_for_update()
    )
    group = await current(db, batch)
    written = 0
    for target, edition in group.missing.items():
        if edition:
            if not parents.values(hit):
                continue
            await parents.remember_profile(db, edition, profile)
        else:
            facts = editor.SeriesFacts(series_id=target.series, revision=target.revision, hit=hit)
            await store_series(
                db, target.identity, batch.parent, facts.model_dump(mode="json"), checked
            )
        written += 1
    return written
