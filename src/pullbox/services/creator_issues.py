"""Reverse creator lookup over verified library observations only."""

from collections import defaultdict

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import CreatorCredit as Credit
from pullbox.models import Issue
from pullbox.schemas.issue import CreatorIssueCredit, CreatorIssueRead
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.services import creator_profiles
from pullbox.services.credited_issues import issue_page


async def list_issues(
    session: AsyncSession,
    profile_id: int,
    *,
    limit: int,
    offset: int,
    include_linked: bool = True,
    include_supplemental: bool = False,
    role: str | None = None,
) -> PaginatedResponse[CreatorIssueRead] | None:
    people = await creator_profiles.group(session, profile_id)
    if not people:
        return None
    ids = [p.id for p in people] if include_linked else [profile_id]
    query = creator_profiles.verified_credits().where(Credit.profile_id.in_(ids))
    if not include_supplemental:
        query = query.where(Credit.scope.not_in(("preview", "supplement")))
    if role is not None:
        query = query.where(func.lower(func.trim(Credit.role)) == role.strip().lower())
    matches = query.with_only_columns(
        Issue.id.label("issue_id"),
        Credit.profile_id,
        Credit.source,
        Credit.scope,
        Credit.role,
        Credit.credited_as,
    ).subquery()
    total = await session.scalar(select(func.count(matches.c.issue_id.distinct()))) or 0
    items: list[CreatorIssueRead] = []
    if offset < total:
        page = await issue_page(session, select(matches.c.issue_id), limit, offset)
        by_issue: dict[int, list[CreatorIssueCredit]] = defaultdict(list)
        rows = await session.execute(
            select(matches)
            .where(matches.c.issue_id.in_([row.id for row in page]))
            .distinct()
            .order_by(
                matches.c.role,
                matches.c.scope,
                matches.c.source,
                matches.c.profile_id,
                matches.c.credited_as,
            )
        )
        for iid, key, source, scope, label, name in rows:
            by_issue[iid].append(
                CreatorIssueCredit(
                    profile_id=key, source=source, scope=scope, role=label, credited_as=name
                )
            )
        for row in page:
            credits = by_issue[row.id]
            items.append(
                CreatorIssueRead(
                    **row.model_dump(),
                    roles=sorted({c.role for c in credits if c.role}),
                    creator_ids=sorted({c.profile_id for c in credits}),
                    credits=credits,
                )
            )
    return PaginatedResponse[CreatorIssueRead](
        items=items, total=total, limit=limit, offset=offset, has_more=offset + limit < total
    )
