"""Non-owning catalog references for LOCG standalone publications."""

import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pullbox.models import Issue, Series
from pullbox.models import LocgEditionParent as Parent
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.models.whats_new import WhatsNewReleaseCache
from pullbox.providers.metadata.locg import SeriesHit, SeriesOverview, SeriesPage
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.schemas.metadata_sources import SourcePolicyRead
from pullbox.services.locg_cache import release_rows
from pullbox.services.locg_editions import LOCG, VERIFIED, Edition, linked_edition
from pullbox.services.locg_series_editor import ProfileContext, profile_values, saved_profile
from pullbox.services.metadata_assembly import supplement

_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,199}")
_FIELDS = {"description", "genres", "keywords", "language"}


def reference(edition: Edition, slug: str | None) -> Parent:
    return Parent(
        issue_identity_id=edition.identity_id,
        confirmation_id=edition.event_id,
        identity_revision=edition.revision,
        external_id=edition.external_id,
        parent_external_id=edition.parent_id,
        slug=slug,
    )


def _current(row: Parent, edition: Edition) -> bool:
    return (
        row.issue_identity_id == edition.identity_id
        and row.identity_revision == edition.revision
        and row.confirmation_id == edition.event_id
        and row.external_id == edition.external_id
        and row.parent_external_id == edition.parent_id
    )


async def _read(db: AsyncSession, edition: Edition) -> Parent | None:
    row = await db.scalar(select(Parent).where(Parent.issue_identity_id == edition.identity_id))
    return row if row and _current(row, edition) else None


async def parent_slugs(db: AsyncSession, books: Sequence[Edition]) -> dict[int, str]:
    """Read verified addresses by edition identity, never by shared catalog ID."""
    if not books:
        return {}
    editions = {book.identity_id: book for book in books}
    rows = await db.scalars(select(Parent).where(Parent.issue_identity_id.in_(editions.keys())))
    return {
        row.issue_identity_id: row.slug
        for row in rows
        if row.slug and _SLUG.fullmatch(row.slug) and _current(row, editions[row.issue_identity_id])
    }


async def remember_address(db: AsyncSession, edition: Edition, slug: str) -> None:
    if (row := await _read(db, edition)) and not row.slug and _SLUG.fullmatch(slug):
        row.slug = slug


async def context(db: AsyncSession, edition: Edition) -> ProfileContext:
    row = await _read(db, edition)
    if not row:
        return ProfileContext()
    return edition_context(row, datetime.now(UTC))


def edition_context(row: Parent, now: datetime) -> ProfileContext:
    slug = row.slug if row.slug and _SLUG.fullmatch(row.slug) else None
    if row.checked_at and row.overview:
        try:
            overview = SeriesOverview.model_validate(row.overview)
        except ValueError:
            return ProfileContext(slug)
        hit = SeriesHit(id=int(row.parent_external_id), title="LOCG", slug=slug, overview=overview)
        return saved_profile(slug, row.checked_at, hit, now)
    return ProfileContext(slug)


def values(hit: SeriesHit) -> dict[str, object]:
    # Dates, title, publisher, binding, run length and format describe the parent, not the book.
    return {key: value for key, value in profile_values(hit).items() if key in _FIELDS}


def supplement_series(
    snapshot: MetadataSnapshot,
    profile: tuple[datetime, SeriesHit],
    policies: Sequence[SourcePolicyRead],
) -> MetadataSnapshot:
    checked, hit = profile
    fields = values(hit)
    # A synopsis of the entire run is a fallback, never a replacement for the book's own.
    if snapshot.values.description:
        fields.pop("description", None)
    return supplement(snapshot, fields, checked, policies)


async def remember_profile(
    db: AsyncSession, edition: Edition, profile: tuple[datetime, SeriesHit]
) -> None:
    checked, hit = profile
    if str(hit.id) != edition.parent_id or not hit.overview:
        return
    row = await _read(db, edition)
    if row and (not row.checked_at or checked > row.checked_at):
        row.overview = hit.overview.model_dump(include=_FIELDS, exclude_none=True)
        row.checked_at = checked


async def _addresses(db: AsyncSession) -> dict[str, str]:
    # Expired discovery can provide a route for an already-proven ID, never metadata.
    slugs: dict[str, set[str]] = {}
    pages = await db.stream_scalars(
        select(Entry.payload)
        .where(
            Entry.provider_name == "locg",
            Entry.cache_kind == "locg-search-v1",
            ~Entry.cache_key.startswith("editions:"),
        )
        .execution_options(yield_per=20)
    )
    async for raw in pages:
        try:
            page = SeriesPage.model_validate_json(json.dumps(raw))
        except (ValueError, TypeError):
            continue
        for hit in page.items:
            if hit.slug:
                slugs.setdefault(str(hit.id), set()).add(hit.slug)
    weeks = await db.stream_scalars(
        select(WhatsNewReleaseCache.payload)
        .order_by(WhatsNewReleaseCache.fetched_at.desc())
        .limit(52)
        .execution_options(yield_per=1)
    )
    async for payload in weeks:
        for item in release_rows(payload):
            series = item.get("series")
            if not isinstance(series, dict):
                continue
            key = str(series.get("locg_series_id"))
            if (
                not re.fullmatch(r"[1-9][0-9]{0,18}", key)
                or str(item.get("locg_series_id", key)) != key
            ):
                continue
            prefix = f"https://leagueofcomicgeeks.com/comics/series/{key}/"
            url = str(series.get("locg_url"))
            if url.startswith(prefix) and _SLUG.fullmatch(
                slug := url[len(prefix) :].removesuffix("/")
            ):
                slugs.setdefault(key, set()).add(slug)
    return {key: next(iter(hints)) for key, hints in slugs.items() if len(hints) == 1}


async def backfill(factory: async_sessionmaker[AsyncSession]) -> int:
    """Recover old selections offline. Never claim an entire series or attach a new issue."""
    last = total = 0
    addresses = None
    while True:
        async with factory.begin() as db:
            ids = (
                await db.scalars(
                    select(Series.id)
                    .join(Issue, Issue.series_id == Series.id)
                    .join(Link, Link.issue_id == Issue.id)
                    .where(
                        Series.id > last,
                        Link.identity_namespace == LOCG,
                        Link.verification_state == VERIFIED,
                        ~select(Parent.id).where(Parent.issue_identity_id == Link.id).exists(),
                        ~select(SeriesExternalIdentity.id)
                        .where(
                            SeriesExternalIdentity.series_id == Series.id,
                            SeriesExternalIdentity.identity_namespace == LOCG,
                        )
                        .exists(),
                    )
                    .order_by(Series.id)
                    .limit(50)
                )
            ).all()
            if not ids:
                return total
            if addresses is None:
                addresses = await _addresses(db)
            for sid in sorted(set(ids)):
                await db.scalar(select(Series.id).where(Series.id == sid).with_for_update())
                edition = await linked_edition(db, sid)
                if not edition or await _read(db, edition):
                    continue
                db.add(reference(edition, addresses.get(edition.parent_id)))
                total += 1
            last = ids[-1]
