"""Local catalog reads for API clients. Scope aggregates and identities to one page."""

from collections import defaultdict

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, Series, StoryArc, StoryArcExternalIdentity
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.publisher import Publisher
from pullbox.models.story_arc import IssueStoryArc
from pullbox.schemas.api_catalog import ArcSummary, IssueSummary, SeriesSummary
from pullbox.services.locg_editions import linked_editions
from pullbox.services.story_arc_membership_policy import (
    missing_chapter_filter,
    resolved_chapter_filter,
)

type Ids = dict[IdentityNamespace, str]
VERIFIED = IdentityVerificationState.VERIFIED


async def series_provider_ids(db: AsyncSession, ids: tuple[int, ...]) -> dict[int, Ids]:
    links: dict[int, Ids] = defaultdict(dict)
    for link in await db.scalars(
        select(SeriesExternalIdentity).where(
            SeriesExternalIdentity.series_id.in_(ids),
            SeriesExternalIdentity.verification_state == VERIFIED,
        )
    ):
        links[link.series_id][link.identity_namespace] = link.external_id
    # An edition is an issue, not a second series ID.
    for sid, edition in (await linked_editions(db, ids)).items():
        if edition.parent_id.isdecimal():
            links[sid][IdentityNamespace.LOCG] = edition.parent_id
    return links


async def series_summaries(db: AsyncSession, rows: list[Series]) -> list[SeriesSummary]:
    if not rows:
        return []
    ids = tuple(row.id for row in rows)
    publishers = await _publishers(
        db, {row.publisher_id for row in rows if row.publisher_id is not None}
    )
    counts = dict(
        (
            await db.execute(
                select(Issue.series_id, func.count())
                .where(Issue.series_id.in_(ids))
                .group_by(Issue.series_id)
            )
        )
        .tuples()
        .all()
    )
    links = await series_provider_ids(db, ids)
    return [
        SeriesSummary(
            id=row.id,
            title=row.title,
            sort_title=row.sort_title,
            publisher=publishers.get(row.publisher_id) if row.publisher_id else None,
            status=row.status,
            year_start=row.year_start,
            year_end=row.year_end,
            monitored=row.monitored,
            issue_count=row.issue_count,
            library_issue_count=counts.get(row.id, 0),
            catalog_state=row.issue_catalog_state,
            catalog_last_checked_at=row.issue_catalog_last_checked_at,
            catalog_last_synced_at=row.issue_catalog_last_synced_at,
            provider_ids=links[row.id],
        )
        for row in rows
    ]


async def _publishers(db: AsyncSession, ids: set[int]) -> dict[int, str]:
    if not ids:
        return {}
    return dict(
        (await db.execute(select(Publisher.id, Publisher.name).where(Publisher.id.in_(ids))))
        .tuples()
        .all()
    )


async def issue_summaries(db: AsyncSession, rows: list[Issue]) -> list[IssueSummary]:
    if not rows:
        return []
    titles = dict(
        (
            await db.execute(
                select(Series.id, Series.title).where(Series.id.in_({i.series_id for i in rows}))
            )
        )
        .tuples()
        .all()
    )
    links: dict[int, Ids] = defaultdict(dict)
    for link in await db.scalars(
        select(IssueExternalIdentity).where(
            IssueExternalIdentity.issue_id.in_([i.id for i in rows]),
            IssueExternalIdentity.verification_state == VERIFIED,
        )
    ):
        links[link.issue_id][link.identity_namespace] = link.external_id
    return [
        IssueSummary(
            id=row.id,
            series_id=row.series_id,
            series_title=titles[row.series_id],
            number=row.effective_issue_number_text,
            title=row.title,
            status=row.status,
            cover_date=row.release_date,
            store_date=row.store_date,
            catalog_page_count=row.catalog_pages,
            provider_ids=links[row.id],
        )
        for row in rows
    ]


async def arc_summaries(db: AsyncSession, rows: list[StoryArc]) -> list[ArcSummary]:
    if not rows:
        return []
    ids = [row.id for row in rows]
    publishers = await _publishers(
        db, {row.publisher_id for row in rows if row.publisher_id is not None}
    )
    counts = {
        arc_id: (total, resolved, missing)
        for arc_id, total, resolved, missing in await db.execute(
            select(
                IssueStoryArc.story_arc_id,
                func.count(),
                func.count().filter(resolved_chapter_filter()),
                func.count().filter(missing_chapter_filter()),
            )
            .where(IssueStoryArc.story_arc_id.in_(ids))
            .group_by(IssueStoryArc.story_arc_id)
        )
    }
    links: dict[int, Ids] = defaultdict(dict)
    for link in await db.scalars(
        select(StoryArcExternalIdentity).where(
            StoryArcExternalIdentity.story_arc_id.in_(ids),
            StoryArcExternalIdentity.namespace == "story_arc",
            StoryArcExternalIdentity.source.in_([item.value for item in IdentityNamespace]),
            StoryArcExternalIdentity.verification_state == VERIFIED,
        )
    ):
        links[link.story_arc_id][IdentityNamespace(link.source)] = link.external_id
    result = []
    for row in rows:
        total, resolved, missing = counts.get(row.id, (0, 0, 0))
        result.append(
            ArcSummary(
                id=row.id,
                title=row.name,
                lifecycle=row.lifecycle,
                monitored=row.monitored,
                publisher=publishers.get(row.publisher_id) if row.publisher_id else None,
                membership_count=total,
                resolved_count=resolved,
                missing_count=missing,
                provider_ids=links[row.id],
            )
        )
    return result


async def require_record[T: (Series, Issue, StoryArc)](
    db: AsyncSession, model: type[T], identifier: int
) -> T:
    row = await db.get(model, identifier)
    if row is None:
        raise NotFoundError(model.__name__, identifier)
    return row
