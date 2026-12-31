"""Select a cover label on write; read accepted labels and distinct cover billing together."""

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from itertools import batched

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_proxy import locg_enabled
from pullbox.models import Issue, IssueVariant, IssueVariantCredit, IssueVariantSource
from pullbox.schemas.metadata_sources import MetadataDomain
from pullbox.services import metadata_sources
from pullbox.services.metadata_assembly import FieldPriority, FieldRank
from pullbox.services.variant_catalog import Group, catalog

# Original keys are UUID hex strings. A regrouped cover cannot claim old listing-based artwork.
REGROUPED_PREFIX = "r:"


async def name_ranks(db: AsyncSession) -> dict[str, FieldRank]:
    policies = await metadata_sources.read_source_policies(db)
    priority = FieldPriority(policies)
    ranks = {
        p.source.value: priority.rank(p.source, MetadataDomain.CORE) for p in policies if p.enabled
    }
    if locg_enabled():
        ranks["locg"] = priority.rank("locg", MetadataDomain.CORE)
    return ranks


def preferred_name(group: Group, ranks: Mapping[str, FieldRank], current: str | None = None) -> str:
    candidates = [r for r in group.rows if r.source in ranks and r.name.strip()]
    if not candidates:
        return (
            current if current and any(r.name == current for r in group.rows) else group.anchor.name
        )
    return min(candidates, key=lambda r: (ranks[r.source], r.id)).name


async def registered(
    db: AsyncSession, issue_ids: Sequence[int]
) -> dict[tuple[int, frozenset[int]], IssueVariant]:
    """Never project a saved name or credits onto a partial or stale cover group."""
    members: dict[IssueVariant, set[int]] = defaultdict(set)
    for variant, lid in await db.execute(
        select(IssueVariant, IssueVariantSource.listing_id)
        .join(IssueVariantSource, IssueVariantSource.variant_id == IssueVariant.id)
        .where(IssueVariant.issue_id.in_(issue_ids), IssueVariantSource.listing_id.is_not(None))
        .execution_options(populate_existing=True)
    ):
        if lid is not None:
            members[variant].add(lid)
    return {(v.issue_id, frozenset(lids)): v for v, lids in members.items()}


async def refresh_names(db: AsyncSession, issue_ids: Sequence[int]) -> None:
    """Re-evaluate managed names without regrouping or changing the cover's identity."""
    await db.execute(
        select(Issue.id).where(Issue.id.in_(issue_ids)).order_by(Issue.id).with_for_update()
    )
    groups = await catalog(db, None, issue_ids=issue_ids)
    candidates = [
        (iid, group)
        for iid, entries in groups.items()
        for group in entries
        if len({r.name for r in group.rows}) > 1
    ]
    if not candidates:
        return
    known = await registered(db, issue_ids)
    ranks = await name_ranks(db)
    for iid, group in candidates:
        variant = known.get((iid, frozenset(r.id for r in group.rows)))
        if variant and any(r.name == variant.name for r in group.rows):
            variant.name = preferred_name(group, ranks, variant.name)


@dataclass(frozen=True)
class CoverCredit:
    source: str
    profile_id: int
    name: str
    role: str


async def cover_credits(
    db: AsyncSession, variant_ids: Sequence[int], *, approved_sources: Collection[int] | None = None
) -> dict[int, list[CoverCredit]]:
    """One visible byline per profile, provider and role on this cover, not per evidence ID."""
    source, credit = IssueVariantSource, IssueVariantCredit
    result: dict[int, dict[CoverCredit, None]] = defaultdict(dict)
    for batch in batched(variant_ids, 400):
        rows = await db.execute(
            select(
                source.id,
                source.variant_id,
                credit.source,
                credit.profile_id,
                credit.credited_as,
                credit.role,
            )
            .join_from(source, credit)
            .where(source.variant_id.in_(batch))
            .order_by(source.id, credit.position, credit.id)
        )
        for sid, vid, provider, profile, name, role in rows:
            if approved_sources is None or sid in approved_sources:
                result[vid][CoverCredit(provider, profile, name, role)] = None
    return {vid: list(credits) for vid, credits in result.items()}
