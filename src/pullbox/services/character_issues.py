"""Reverse lookup by one local character incarnation, with no provider I/O."""

from collections import Counter, defaultdict

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.issue_numbers import format_issue_number
from pullbox.models import CharacterOccurrence, ContentAppearance, Issue, LibraryCharacter, Series
from pullbox.schemas.issue import CharacterIssueRead
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.services.character_links import profile_groups
from pullbox.services.character_registry import appearances, supplemental


async def list_issues(
    session: AsyncSession,
    character_id: int,
    *,
    role: str | None,
    include_supplemental: bool,
    include_linked: bool = False,
    limit: int,
    offset: int,
) -> PaginatedResponse[CharacterIssueRead] | None:
    ids = {character_id}
    if include_linked:
        groups = await profile_groups(session, {character_id})
        ids.update(p.id for p in groups.get(character_id, ()))
    query = appearances(include_supplemental=include_supplemental).where(
        LibraryCharacter.id.in_(ids)
    )
    if role is not None:
        query = query.where(func.lower(func.trim(ContentAppearance.role)) == role.strip().lower())
    credits = query.with_only_columns(
        Issue.id.label("issue_id"),
        LibraryCharacter.id.label("character_id"),
        ContentAppearance.role,
        supplemental().label("extra"),
        CharacterOccurrence.appearance_id.is_(None).label("issue_wide"),
    ).subquery()
    total = await session.scalar(select(func.count(credits.c.issue_id.distinct()))) or 0
    if not total:
        # A known character with only previews or a nonmatching role has an empty page.
        known = appearances(include_supplemental=True).where(LibraryCharacter.id == character_id)
        if not await session.scalar(select(known.exists())):
            return None

    items: list[CharacterIssueRead] = []
    if offset < total:
        # Page library issues first so multiple stories cannot split an issue across pages.
        page = (
            await session.execute(
                select(
                    Issue.id,
                    Issue.series_id,
                    Series.title.label("series_title"),
                    Series.year_start.label("series_year"),
                    Issue.issue_number,
                    Issue.issue_number_text,
                    Issue.title,
                    Issue.release_date,
                    Issue.status,
                    Issue.library_file.has().label("has_file"),
                )
                .join(Series, Series.id == Issue.series_id)
                .where(Issue.id.in_(select(credits.c.issue_id)))
                .order_by(
                    Series.sort_title,
                    Series.year_start.asc().nulls_last(),
                    Series.id,
                    Issue.issue_number,
                    Issue.issue_number_text.asc().nulls_last(),
                    Issue.id,
                )
                .limit(limit)
                .offset(offset)
            )
        ).all()
        stories: Counter[int] = Counter()
        extras: Counter[int] = Counter()
        roles: dict[int, set[str]] = defaultdict(set)
        matched: dict[int, set[int]] = defaultdict(set)
        issue_wide: set[int] = set()
        for iid, cid, label, extra, broad, count in await session.execute(
            select(credits, func.count())
            .where(credits.c.issue_id.in_([row.id for row in page]))
            .group_by(*credits.c)
        ):
            matched[iid].add(cid)
            if broad:
                issue_wide.add(iid)
            elif extra:
                extras[iid] += count
            else:
                stories[iid] += count
            if label:
                roles[iid].add(label)
        items = [
            CharacterIssueRead(
                id=row.id,
                series_id=row.series_id,
                series_title=row.series_title,
                series_year=row.series_year,
                issue_number_text=row.issue_number_text or format_issue_number(row.issue_number),
                title=row.title,
                release_date=row.release_date,
                status=row.status,
                has_file=row.has_file,
                # Issue-wide provider credits corroborate a story, not a second appearance.
                appearance_count=max(stories[row.id], int(row.id in issue_wide)) + extras[row.id],
                supplemental_count=extras[row.id],
                roles=sorted(roles[row.id]),
                character_ids=sorted(matched[row.id]),
            )
            for row in page
        ]
    return PaginatedResponse[CharacterIssueRead](
        items=items, total=total, limit=limit, offset=offset, has_more=offset + limit < total
    )
