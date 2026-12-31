"""Reverse creator lookup over verified library observations only."""

from collections import defaultdict

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import CreatorCredit as Credit
from pullbox.models import CreatorProfile, Issue, IssueVariantCredit
from pullbox.schemas.issue import CreatorIssueCredit, CreatorIssueRead
from pullbox.schemas.metadata_credits import canonical_role
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.services import creator_profiles
from pullbox.services.credited_issues import issue_page
from pullbox.services.issue_creator_links import target
from pullbox.services.relationship_projection import creator_memberships


async def list_issues(
    session: AsyncSession,
    profile_id: int,
    *,
    limit: int,
    offset: int,
    include_linked: bool = True,
    include_supplemental: bool = False,
    role: str | None = None,
    library: bool = False,
) -> PaginatedResponse[CreatorIssueRead] | None:
    people = await creator_profiles.group(session, profile_id)
    if not people:
        return None
    ids = [p.id for p in people] if include_linked else [profile_id]
    if library:
        return (await _saved_page(session, ids, limit, offset, role or ""))[0]
    return await _page(session, ids, limit, offset, include_supplemental, role)


# A cover penciller is not an interior penciller. The API still returns raw
# role and scope separately; profile filters and badges use the scoped label.
_role = func.lower(func.trim(Credit.role))
_scoped_role = case(
    ((Credit.scope == "cover") & (_role == ""), "cover"),
    ((Credit.scope == "cover") & ~_role.startswith("cover"), "cover: " + _role),
    else_=_role,
)


async def profile_page(
    session: AsyncSession,
    people: tuple[CreatorProfile, ...],
    *,
    limit: int,
    offset: int,
    role: str,
    library: bool = False,
) -> tuple[PaginatedResponse[CreatorIssueRead], list[str]]:
    ids = [p.id for p in people]
    if library:
        return await _saved_page(session, ids, limit, offset, role)
    roles = await session.scalars(
        creator_profiles.verified_credits()
        .where(Credit.profile_id.in_(ids), Credit.scope.not_in(("preview", "supplement")))
        .with_only_columns(_scoped_role)
        .distinct()
    )
    result = await _page(session, ids, limit, offset, False, role or None, scoped=True)
    return result, sorted(r for r in roles if r)


async def _saved_page(
    session: AsyncSession, ids: list[int], limit: int, offset: int, role: str
) -> tuple[PaginatedResponse[CreatorIssueRead], list[str]]:
    # Select from the same complete issue billing as the cards. Filtering by
    # person first would hide competitors and make an ambiguous name unique.
    candidates = await session.scalars(
        creator_profiles.verified_credits()
        .where(Credit.profile_id.in_(ids), Credit.scope != "preview")
        .with_only_columns(Issue.id)
        .union(
            creator_profiles.verified_variant_credits()
            .where(IssueVariantCredit.profile_id.in_(ids))
            .with_only_columns(Issue.id)
        )
    )
    billing, groups = await creator_memberships(session, candidates.all())
    anchors = {groups[p][0].id for p in ids if p in groups}
    role = canonical_role(role)
    accepted: dict[int, list[str]] = {}
    roles: set[str] = set()
    for iid, row in billing.items():
        if not (anchors & row.linked.keys()):
            continue
        labels = {r for key in anchors for r in row.roles(key)}
        roles.update(labels)
        if not role or role in labels:
            accepted[iid] = sorted(labels)
    total = len(accepted)
    items: list[CreatorIssueRead] = []
    if offset < total:
        query = select(Issue.id).where(Issue.id.in_(accepted.keys()))
        page = await issue_page(session, query, limit, offset)
        items = [
            CreatorIssueRead(
                **item.model_dump(),
                roles=accepted[item.id],
                creator_ids=ids,
                credits=[
                    CreatorIssueCredit(
                        profile_id=anchor,
                        source="library",
                        scope=target(label),
                        role=label,
                        credited_as=credit.name,
                    )
                    for anchor in sorted(anchors)
                    for credit in billing[item.id].linked.get(anchor, ())
                    for label in credit.role.split(", ")
                ],
            )
            for item in page
        ]
    return PaginatedResponse[CreatorIssueRead](
        items=items, total=total, limit=limit, offset=offset, has_more=offset + limit < total
    ), sorted(roles)


async def _page(
    session: AsyncSession,
    ids: list[int],
    limit: int,
    offset: int,
    include_supplemental: bool,
    role: str | None,
    *,
    scoped: bool = False,
) -> PaginatedResponse[CreatorIssueRead]:
    query = creator_profiles.verified_credits().where(Credit.profile_id.in_(ids))
    if not include_supplemental:
        query = query.where(Credit.scope.not_in(("preview", "supplement")))
    if role is not None:
        query = query.where((_scoped_role if scoped else _role) == role.strip().lower())
    matches = query.with_only_columns(
        Issue.id.label("issue_id"),
        Credit.profile_id,
        Credit.source,
        Credit.scope,
        (_scoped_role if scoped else Credit.role).label("role"),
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
