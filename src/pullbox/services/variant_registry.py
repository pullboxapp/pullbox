"""Materialize the verified cover catalog without fetching artwork or inferring ownership."""

from __future__ import annotations

from collections import Counter, defaultdict
from itertools import batched
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import delete, insert, select, update

from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import (
    Issue,
    IssueCoverListing,
    IssueVariant,
    IssueVariantSource,
    LibraryFileVariant,
)
from pullbox.models.config import SystemConfig
from pullbox.models.issue_variant import IssueCoverRecovery, primary_cover
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.services.variant_catalog import Group, _evidence, catalog, needs_label_check
from pullbox.services.variant_presentation import (
    REGROUPED_PREFIX,
    name_ranks,
    preferred_name,
    refresh_names,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_BATCH = 200
_NAMES_UPGRADED = "variant_cover_names_v1"


def _unique(values: Iterable[str | None]) -> str | None:
    known = {v for v in values if v}
    return known.pop() if len(known) == 1 else None


def _regrouped_key() -> str:
    return (REGROUPED_PREFIX + uuid4().hex)[:32]


def _details(group: Group) -> dict[str, object]:
    facts = [_evidence(row) for row in group.rows]
    number = _unique(f.printing for f in facts)
    printing = int(number or 0) or None
    styles = set().union(*(f.special for f in facts))
    category = _unique(r.category for r in group.rows if r.category != "other") or "other"
    return {
        "name": group.anchor.name,
        "designation": _unique(f.letter for f in facts),
        "category": category,
        "is_reprint": category == "reprint" or (printing or 0) > 1,
        "printing": printing,
        "ratio": _unique(f.ratio for f in facts),
        "finish": _unique(styles & {"foil", "metal", "lenticular"}),
        "treatment": ", ".join(
            sorted(
                styles
                & {"blank", "virgin", "sketch", "wraparound", "connecting", "frame", "facsimile"}
            )
        )
        or None,
    }


def _assign(groups: list[Group], owners: dict[int, int]) -> dict[int, int]:
    """Prefer the strongest overlap, then the oldest ID. A split cannot reuse an ID twice."""
    candidates: list[tuple[int, int, int]] = []
    for i, group in enumerate(groups):
        counts = Counter(owners[r.id] for r in group.rows if r.id in owners)
        candidates.extend((-count, old, i) for old, count in counts.items())
    assigned: dict[int, int] = {}
    taken: set[int] = set()
    for _, old, i in sorted(candidates):
        if i not in assigned and old not in taken:
            assigned[i] = old
            taken.add(old)
    return assigned


async def _sync_batch(
    db: AsyncSession, ids: Sequence[int], *, preserve_names: bool = False
) -> None:
    # Lock in issue order before reading either the registry or current evidence.
    scope = list(
        await db.scalars(
            select(Issue.id).where(Issue.id.in_(ids)).order_by(Issue.id).with_for_update()
        )
    )
    if not scope:
        return
    link = IssueExternalIdentity
    bases: dict[int, list[int]] = defaultdict(list)
    for iid, lid in await db.execute(
        select(link.issue_id, link.id).where(
            link.issue_id.in_(scope), link.verification_state == IdentityVerificationState.VERIFIED
        )
    ):
        bases[iid].append(lid)
    grouped = await catalog(db, None, issue_ids=scope)
    competing = any(
        len({r.name for r in group.rows}) > 1 for groups in grouped.values() for group in groups
    )
    ranks = await name_ranks(db) if competing else {}
    old: dict[int, IssueVariant] = {}
    primaries: dict[int, IssueVariant] = {}
    owners: dict[int, int] = {}
    sources: dict[tuple[int | None, int | None], tuple[int, int]] = {}
    for variant, source in await db.execute(
        select(IssueVariant, IssueVariantSource)
        .outerjoin(IssueVariantSource, IssueVariantSource.variant_id == IssueVariant.id)
        .where(IssueVariant.issue_id.in_(scope))
        .execution_options(populate_existing=True)
    ):
        old[variant.id] = variant
        if variant.variant_key == "primary":
            primaries[variant.issue_id] = variant
        if source:
            sources[source.identity_id, source.listing_id] = (source.id, variant.id)
            if source.listing_id is not None:
                owners[source.listing_id] = variant.id

    prior_sizes = Counter(owners.values()) if preserve_names else Counter()
    obsolete = set(old)
    ambiguous: set[int] = set()
    desired: list[tuple[tuple[int, str], int | None, int | None]] = []
    new: list[dict[str, object]] = []
    keys = {(v.issue_id, v.variant_key): v.id for v in old.values()}
    for iid in scope:
        primary = primaries.get(iid)
        if primary is None:
            new.append(primary_cover(iid))
        else:
            obsolete.discard(primary.id)
        desired.extend(((iid, "primary"), lid, None) for lid in bases[iid])
        groups = grouped.get(iid, [])
        # Only one-to-one continuity can carry a file choice or cached image.
        # Adding/removing corroboration alone is not a split or a merge.
        origins = [{owners[r.id] for r in group.rows if r.id in owners} for group in groups]
        reused = Counter(vid for group_ids in origins for vid in group_ids)
        ambiguous.update(vid for vid, count in reused.items() if count > 1)
        ambiguous.update(vid for group_ids in origins if len(group_ids) > 1 for vid in group_ids)
        assigned = _assign(groups, owners)
        for i, group in enumerate(groups):
            details = _details(group)
            current = old[assigned[i]] if i in assigned else None
            if (
                preserve_names
                and current
                and prior_sizes[current.id] == len(group.rows)
                and all(owners.get(r.id) == current.id for r in group.rows)
            ):
                # A startup designation check is not a provider refresh.
                details["name"] = current.name
            else:
                details["name"] = preferred_name(group, ranks, current.name if current else None)
            if current is not None:
                if current.id in ambiguous:
                    # Keep the relational ID but retire stale URLs, forms and recovery proofs.
                    current.variant_key = _regrouped_key()
                    keys[iid, current.variant_key] = current.id
                key = current.variant_key
                obsolete.discard(current.id)
                for field, value in details.items():
                    if getattr(current, field) != value:
                        setattr(current, field, value)
            else:
                key = _regrouped_key() if ambiguous.intersection(origins[i]) else uuid4().hex
                new.append({"issue_id": iid, "variant_key": key, **details})
            desired.extend(((iid, key), None, row.id) for row in group.rows)

    await db.flush()
    for changed in batched(sorted(ambiguous), _BATCH):
        await db.execute(
            delete(IssueCoverRecovery).where(IssueCoverRecovery.variant_id.in_(changed))
        )
        await db.execute(
            update(LibraryFileVariant)
            .where(LibraryFileVariant.variant_id.in_(changed))
            .values(variant_id=None, revision=uuid4().hex)
        )
    if new:
        inserted = await db.execute(
            insert(IssueVariant).returning(
                IssueVariant.id, IssueVariant.issue_id, IssueVariant.variant_key
            ),
            new,
            execution_options={"render_nulls": True},
        )
        for vid, iid, key in inserted:
            keys[iid, key] = vid
    additions = []
    moves = []
    for k, identity_id, rid in desired:
        previous = sources.pop((identity_id, rid), None)
        if previous is None:
            additions.append({"variant_id": keys[k], "identity_id": identity_id, "listing_id": rid})
        elif previous[1] != keys[k]:
            # Credits and identifiers follow the evidence through a merge or split.
            moves.append({"id": previous[0], "variant_id": keys[k]})
    if moves:
        await db.execute(update(IssueVariantSource), moves)
    for stale in batched((sid for sid, _ in sources.values()), _BATCH):
        await db.execute(delete(IssueVariantSource).where(IssueVariantSource.id.in_(stale)))
    for removed in batched(sorted(obsolete), _BATCH):
        await db.execute(delete(IssueVariant).where(IssueVariant.id.in_(removed)))
    if additions:
        await db.execute(
            insert(IssueVariantSource), additions, execution_options={"render_nulls": True}
        )
    if grouped:
        from pullbox.services.variant_facts import record_listings

        await record_listings(db, scope)


async def synchronize(db: AsyncSession, issue_ids: Iterable[int]) -> None:
    """Reconcile only touched issues inside the caller's transaction."""
    await db.flush()
    for batch in batched(sorted(set(issue_ids)), _BATCH):
        await _sync_batch(db, batch)


async def label_issues(db: AsyncSession, source_ids: Sequence[int] | None = None) -> set[int]:
    """Find registered covers whose grouping can change with embedded letters or short ordinals."""
    listing = IssueCoverListing
    query = (
        select(IssueVariant.issue_id, listing.source, listing.name)
        .join_from(IssueVariant, IssueVariantSource)
        .join_from(IssueVariantSource, listing)
    )
    if source_ids is not None:
        query = query.where(IssueVariantSource.id.in_(source_ids))
    else:
        query = query.where(listing.name.ilike("%cover%") | listing.name.ilike("%print%"))
    rows = await db.stream(query.execution_options(yield_per=400))
    return {iid async for iid, source, name in rows if needs_label_check(source, name)}


async def reconcile_labels(factory: async_sessionmaker[AsyncSession]) -> None:
    async with factory() as db:
        affected = await label_issues(db)
    for batch in batched(sorted(affected), _BATCH):
        async with factory.begin() as db:
            await _sync_batch(db, batch, preserve_names=True)


async def upgrade_names(factory: async_sessionmaker[AsyncSession]) -> None:
    """Adopt the configured order once. Settings changes alone must not rewrite labels."""
    async with factory() as db:
        if await db.get(SystemConfig, _NAMES_UPGRADED) is not None:
            return
    last = None
    query = (
        select(IssueVariant.issue_id)
        .where(IssueVariant.variant_key != "primary")
        .distinct()
        .order_by(IssueVariant.issue_id)
        .limit(_BATCH)
    )
    while True:
        async with factory.begin() as db:
            ids = list(
                await db.scalars(
                    query if last is None else query.where(IssueVariant.issue_id > last)
                )
            )
            if not ids:
                await db.merge(SystemConfig(key=_NAMES_UPGRADED, value="true", value_type="bool"))
                return
            await refresh_names(db, ids)
            last = ids[-1]


async def links_changed(db: AsyncSession, kind: MetadataEntityKind, ids: Iterable[int]) -> None:
    if kind == MetadataEntityKind.ISSUE:
        await synchronize(db, ids)
    elif kind == MetadataEntityKind.SERIES:
        # A change to a series link can invalidate the parent behind an existing listing.
        for batch in batched(ids, _BATCH):
            touched = await db.scalars(
                select(Issue.id)
                .join(IssueExternalIdentity, IssueExternalIdentity.issue_id == Issue.id)
                .join(IssueCoverListing, IssueCoverListing.identity_id == IssueExternalIdentity.id)
                .where(Issue.series_id.in_(batch))
                .distinct()
            )
            await synchronize(db, touched)


async def backfill(factory: async_sessionmaker[AsyncSession]) -> int:
    """Each committed primary marks one fully reconciled issue, safe to resume on restart."""
    done = 0
    missing = (
        ~select(IssueVariant.id)
        .where(IssueVariant.issue_id == Issue.id, IssueVariant.variant_key == "primary")
        .exists()
    )
    query = select(Issue.id).where(missing).order_by(Issue.id).limit(_BATCH)
    last: int | None = None
    while True:
        async with factory.begin() as db:
            ids = list(await db.scalars(query if last is None else query.where(Issue.id > last)))
            if not ids:
                break
            await synchronize(db, ids)
            last = ids[-1]
            done += len(ids)
    from pullbox.services.variant_backfill import backfill_facts

    await backfill_facts(factory)
    await reconcile_labels(factory)
    await upgrade_names(factory)
    return done
