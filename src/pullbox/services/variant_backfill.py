"""Resume indexing saved cover evidence in small batches, with no network reads."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

from sqlalchemy import func, select, update

from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import CreatorCredit, CreatorProfile, Issue, IssueCoverListing, IssueVariant
from pullbox.models import IssueVariantSource as Source
from pullbox.models.metadata_identity import (
    IssueExternalIdentity as Link,
)
from pullbox.models.metadata_identity import (
    IssueProviderObservation,
)
from pullbox.models.metadata_identity import (
    SeriesExternalIdentity as Parent,
)
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.schemas.creator import billing
from pullbox.services import variant_facts as facts
from pullbox.services.creator_profiles import verified_credits
from pullbox.services.editor_observations import Binding
from pullbox.services.gcd_local_activation import active_snapshot
from pullbox.services.metadata_discovery import MetadataSourceError
from pullbox.services.metadata_sources import read_source_policies

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


async def _billing(
    db: AsyncSession,
    links: dict[int, int],
    codes: dict[tuple[int, str], facts.Codes],
    credits: facts.CreditMap,
) -> None:
    from pullbox.services.locg_issue_editor import verified_observation

    if not links:
        return
    saved = await db.execute(
        select(IssueProviderObservation, Link, Parent, Issue)
        .join_from(IssueProviderObservation, Link)
        .join_from(IssueProviderObservation, Parent)
        .join(Issue, Issue.id == Link.issue_id)
        .where(
            Link.id.in_(links.keys()),
            Link.identity_namespace == "locg",
            Parent.identity_namespace == "locg",
            Parent.series_id == Issue.series_id,
            Parent.verification_state == "verified",
            IssueProviderObservation.source == "locg",
        )
    )
    for record, link, parent, issue in saved:
        seen = verified_observation(
            record,
            Binding(link.id, link.revision, parent.id, parent.revision),
            link.external_id,
            parent.external_id,
            issue.effective_issue_number_text,
        )
        if seen:
            detail = seen[1]
            codes[links[link.id], "locg"] = facts.codes(
                detail.upc, detail.isbn, detail.distributor_sku, typed_upc=True
            )
    # Historical UPCs came from the provider's main issue response. They do
    # not establish that its issue-wide cover roster worked on the base cover.
    rows = await db.execute(
        verified_credits()
        .add_columns(CreatorProfile.external_id)
        .where(
            CreatorCredit.identity_id.in_(links.keys()),
            CreatorCredit.scope == "cover",
            CreatorCredit.source.in_(("metron_api", "locg")),
        )
        .order_by(CreatorCredit.position)
    )
    observed: dict[tuple[int, str], set[str]] = defaultdict(set)
    for row, person in rows:
        pair = links[row.identity_id], row.source
        if row.cover_upc:
            observed[pair].add(row.cover_upc)
        if row.source == "locg" and not row.content_external_id:
            entries = billing(
                person, row.credited_as, row.raw_role, scope="cover", role_id=row.role_id
            )
            credits[pair] = credits.get(pair, ()) + entries
    for pair, upcs in observed.items():
        if len(upcs) == 1:
            for scheme, value in facts.codes(upcs.pop(), None, None, typed_upc=True).items():
                codes.setdefault(pair, {}).setdefault(scheme, value)


async def _batch(db: AsyncSession, keys: list[int], local: GcdLocalSource | None) -> int:
    listing = IssueCoverListing
    rows = await db.execute(
        select(Source.id, Link, Parent.external_id, listing)
        .join_from(Source, IssueVariant)
        .join(Issue, Issue.id == IssueVariant.issue_id)
        .outerjoin(listing, listing.id == Source.listing_id)
        .join(Link, Link.id == func.coalesce(Source.identity_id, listing.identity_id))
        .outerjoin(
            Parent,
            (Parent.series_id == Issue.series_id)
            & (Parent.identity_namespace == Link.identity_namespace)
            & (Parent.verification_state == "verified"),
        )
        .where(
            Source.id.in_(keys), Link.issue_id == Issue.id, Link.verification_state == "verified"
        )
    )
    codes: dict[tuple[int, str], facts.Codes] = {}
    credits: facts.CreditMap = {}
    primary = {}
    expected: dict[int, tuple[int, int | None]] = {}
    gcd: dict[int, int] = {}
    for key, link, parent, item in rows:
        if item:
            codes[key, item.source] = facts.codes(
                item.barcode, item.isbn, item.sku, typed_upc=item.source == "metron_api"
            )
        else:
            primary[link.id] = key
        if (
            local
            and parent
            and link.identity_namespace == "gcd"
            and (not item or item.source == "gcd_local")
        ):
            remote = int((item.external_id or "0") if item else link.external_id)
            if 0 < remote < 2**63:
                expected[remote] = (int(parent), int(link.external_id) if item else None)
                gcd[remote] = key
    completed = set(keys)
    if expected and local:
        try:
            fronts = await local.cover_facts(expected)
        except MetadataSourceError:
            # Keep the pending sources eligible for the next startup. Continue
            # with the other providers and the saved identifiers in this batch.
            completed.difference_update(gcd.values())
        else:
            for remote, front in fronts.items():
                pair = gcd[remote], "gcd_local"
                credits[pair] = front.credits
                for scheme, value in facts.codes(front.barcode, front.isbn, None).items():
                    codes.setdefault(pair, {}).setdefault(scheme, value)
    await _billing(db, primary, codes, credits)
    await facts.save_codes(db, codes, missing_only=True)
    await facts.save_credits(db, credits)
    await db.execute(update(Source).where(Source.id.in_(completed)).values(indexed_at=func.now()))
    return len(completed)


async def backfill_facts(factory: async_sessionmaker[AsyncSession]) -> int:
    done = 0
    last = 0
    while True:
        async with factory.begin() as db:
            keys = list(
                await db.scalars(
                    select(Source.id)
                    .where(Source.indexed_at.is_(None), Source.id > last)
                    .order_by(Source.id)
                    .limit(250)
                    .with_for_update()
                )
            )
            if not keys:
                return done
            snapshot = await active_snapshot(db)
            local = None
            if snapshot and any(
                p.enabled and p.source == MetadataSource.GCD_LOCAL
                for p in await read_source_policies(db)
            ):
                local = GcdLocalSource(snapshot)
            done += await _batch(db, keys, local)
            last = keys[-1]
