"""Reverse lookup by one local character incarnation, with no provider I/O."""

from collections import defaultdict

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import ContentAppearance, Issue, LibraryCharacter
from pullbox.schemas.issue import CharacterIssueRead
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.services.character_links import ProfileGroup, profile_groups
from pullbox.services.character_registry import appearances, supplemental
from pullbox.services.credited_issues import issue_page
from pullbox.services.relationship_projection import character_memberships
from pullbox.services.story_evidence import shared_character_stories


async def list_issues(
    session: AsyncSession,
    character_id: int,
    *,
    role: str | None,
    include_supplemental: bool,
    include_linked: bool = False,
    library: bool = False,
    limit: int,
    offset: int,
) -> PaginatedResponse[CharacterIssueRead] | None:
    if include_linked or library:
        _, result = await linked_issues(
            session,
            character_id,
            role=role,
            include_supplemental=include_supplemental,
            library=library,
            limit=limit,
            offset=offset,
        )
        return result
    return await _for_ids(
        session,
        {character_id},
        role=role,
        include_supplemental=include_supplemental,
        limit=limit,
        offset=offset,
    )


async def linked_issues(
    session: AsyncSession,
    character_id: int,
    *,
    limit: int,
    offset: int,
    role: str | None = None,
    include_supplemental: bool = False,
    library: bool = False,
) -> tuple[ProfileGroup, PaginatedResponse[CharacterIssueRead] | None]:
    """Use one verified group for both the navigation header and its issue list."""
    group = (await profile_groups(session, {character_id})).get(character_id, ())
    if not group:
        return (), None
    ids = {p.id for p in group}
    saved_names: dict[int, list[str]] | None = None
    inferred: frozenset[int] = frozenset()
    if library:
        candidates = await session.scalars(
            appearances(include_supplemental=True)
            .where(LibraryCharacter.id.in_(ids))
            .with_only_columns(Issue.id)
            .distinct()
        )
        casts, _ = await character_memberships(session, candidates.all())
        saved_names = {
            iid: [name for name, pid in cast.saved if pid in ids]
            for iid, cast in casts.items()
            if ids & cast.linked
        }
        inferred = frozenset(
            c.inferred_content_id for c in casts.values() if c.inferred_content_id is not None
        )
    result = await _for_ids(
        session,
        ids,
        saved_names=saved_names,
        inferred=inferred,
        role=role,
        include_supplemental=include_supplemental,
        limit=limit,
        offset=offset,
    )
    return group, result


async def _for_ids(
    session: AsyncSession,
    ids: set[int],
    *,
    role: str | None,
    include_supplemental: bool,
    limit: int,
    offset: int,
    saved_names: dict[int, list[str]] | None = None,
    inferred: frozenset[int] = frozenset(),
) -> PaginatedResponse[CharacterIssueRead] | None:
    query = appearances(include_supplemental=include_supplemental, inferred=inferred).where(
        LibraryCharacter.id.in_(ids)
    )
    if saved_names is not None:
        query = query.where(Issue.id.in_(saved_names.keys()))
    if role is not None:
        query = query.where(func.lower(func.trim(ContentAppearance.role)) == role.strip().lower())
    credits = query.with_only_columns(
        Issue.id.label("issue_id"),
        LibraryCharacter.id.label("character_id"),
        ContentAppearance.role,
        supplemental(inferred).label("extra"),
        ContentAppearance.content_id,
    ).subquery()
    total = await session.scalar(select(func.count(credits.c.issue_id.distinct()))) or 0
    if not total:
        # A known character with only previews or a nonmatching role has an empty page.
        known = appearances(include_supplemental=True).where(LibraryCharacter.id.in_(ids))
        if not await session.scalar(select(known.exists())):
            return None

    items: list[CharacterIssueRead] = []
    if offset < total:
        # Page library issues first so multiple stories cannot split an issue across pages.
        page = await issue_page(session, select(credits.c.issue_id), limit, offset)
        stories: dict[int, set[int]] = defaultdict(set)
        extras: dict[int, set[int]] = defaultdict(set)
        roles: dict[int, set[str]] = defaultdict(set)
        matched: dict[int, set[int]] = defaultdict(set)
        issue_wide: set[int] = set()
        for iid, cid, label, extra, content_id in await session.execute(
            select(credits).where(credits.c.issue_id.in_([row.id for row in page])).distinct()
        ):
            matched[iid].add(cid)
            # A story can credit the same character more than once, even in different roles.
            if content_id is None:
                issue_wide.add(iid)
            elif extra:
                extras[iid].add(content_id)
            else:
                stories[iid].add(content_id)
            if label:
                roles[iid].add(label)
        shared = await shared_character_stories(
            session,
            {i: ids for i, ids in stories.items() if len(ids) == 2 and len(matched[i]) > 1},
        )
        items = [
            CharacterIssueRead(
                **row.model_dump(),
                # Issue-wide provider credits corroborate a story, not a second appearance.
                appearance_count=max(
                    len(stories[row.id]) - int(row.id in shared), int(row.id in issue_wide)
                )
                + len(extras[row.id]),
                supplemental_count=len(extras[row.id]),
                roles=sorted(roles[row.id]),
                character_ids=sorted(matched[row.id]),
                saved_names=saved_names[row.id] if saved_names is not None else [],
            )
            for row in page
        ]
    return PaginatedResponse[CharacterIssueRead](
        items=items, total=total, limit=limit, offset=offset, has_more=offset + limit < total
    )
