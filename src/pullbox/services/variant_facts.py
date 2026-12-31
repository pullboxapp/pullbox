"""Provider facts for one cover. No caption matching or file/issue credit mutation."""

from __future__ import annotations

from itertools import batched
from typing import TYPE_CHECKING

from sqlalchemy import insert, select

from pullbox.core.issue_barcodes import barcode_gtin, upc_supplement
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import IssueCoverListing as Listing
from pullbox.models import IssueVariant as Variant
from pullbox.models import IssueVariantCredit as Credit
from pullbox.models import IssueVariantIdentifier as Code
from pullbox.models import IssueVariantSource as Source
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.services import creator_registry

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.schemas.creator import CreatorEvidence

type Codes = dict[str, tuple[str, str, str | None]]
type CreditMap = dict[tuple[int, str], tuple[CreatorEvidence, ...]]


def codes(
    barcode: str | None, isbn: str | None, sku: str | None, *, typed_upc: bool = False
) -> Codes:
    result: Codes = {}
    if barcode:
        upc = barcode_gtin("upc", barcode)
        gtin = None if typed_upc else barcode_gtin("gtin", barcode)
        if upc and (not gtin or gtin == upc):
            result["upc"] = (barcode, upc, upc_supplement(barcode))
        elif gtin and not upc:
            result["gtin"] = (barcode, gtin, None)
    if isbn and (normalized := barcode_gtin("isbn", isbn)):
        result["isbn"] = (isbn, normalized, None)
    if sku and sku.isprintable() and sku.strip() and len(sku) <= 255:
        result["sku"] = (sku, sku, None)
    return result


async def save_codes(
    db: AsyncSession, facts: dict[tuple[int, str], Codes], *, missing_only: bool = False
) -> None:
    for batch in batched([key for key, value in facts.items() if value], 300):
        existing = {
            (r.source_id, r.source, r.scheme): r
            for r in await db.scalars(
                select(Code).where(Code.source_id.in_([key for key, _ in batch]))
            )
        }
        additions = []
        for key, source in batch:
            for scheme, (literal, normalized, supplement) in facts[key, source].items():
                if row := existing.get((key, source, scheme)):
                    if missing_only or (
                        row.normalized == normalized
                        and len(row.supplement or "") > len(supplement or "")
                    ):
                        continue
                    row.literal, row.normalized, row.supplement = literal, normalized, supplement
                else:
                    additions.append(
                        dict(
                            source_id=key,
                            source=source,
                            scheme=scheme,
                            literal=literal,
                            normalized=normalized,
                            supplement=supplement,
                        )
                    )
        if additions:
            await db.execute(insert(Code), additions, execution_options={"render_nulls": True})


async def save_credits(db: AsyncSession, facts: CreditMap) -> None:
    for source, namespace in (("locg", "locg"), ("gcd_local", "gcd")):
        groups = {
            key: creator_registry.keyed(tuple(c for c in items if c.scope == "cover"))
            for (key, provider), items in facts.items()
            if source == provider and items
        }
        if not groups:
            continue
        profiles = await creator_registry.ensure_profiles(
            db, namespace, {c.person_id: c for group in groups.values() for c in group.values()}
        )
        for batch in batched(groups, 300):
            changed = set()
            existing = {
                (r.source_id, r.credit_key): r
                for r in await db.scalars(
                    select(Credit).where(Credit.source_id.in_(batch), Credit.source == source)
                )
            }
            additions = []
            for key in batch:
                for pos, (token, c) in enumerate(groups[key].items()):
                    if row := existing.get((key, token)):
                        if row.credited_as != c.credited_as:
                            changed.add(key)
                        row.credited_as, row.raw_role, row.position = c.credited_as, c.raw_role, pos
                        continue
                    changed.add(key)
                    additions.append(
                        dict(
                            source_id=key,
                            source=source,
                            profile_id=profiles[c.person_id],
                            position=pos,
                            credit_key=token,
                            role=c.role,
                            raw_role=c.raw_role,
                            credit_id=c.credit_id,
                            role_id=c.role_id,
                            name_id=c.name_id,
                            credited_as=c.credited_as,
                            content_external_id=c.content_external_id,
                        )
                    )
            if additions:
                await db.execute(
                    insert(Credit), additions, execution_options={"render_nulls": True}
                )
            if changed and source == "gcd_local":
                # The first catalog pass precedes the listing-specific front credits.
                from pullbox.services.variant_registry import label_issues, synchronize

                await synchronize(db, await label_issues(db, sorted(changed)))


async def record_listings(db: AsyncSession, ids: Sequence[int]) -> None:
    await save_codes(
        db,
        {
            (key, row.source): codes(
                row.barcode, row.isbn, row.sku, typed_upc=row.source == "metron_api"
            )
            for key, row in await db.execute(
                select(Source.id, Listing)
                .join_from(Source, Listing)
                .join(Variant, Variant.id == Source.variant_id)
                .where(Variant.issue_id.in_(ids))
            )
        },
    )


async def record_primary(
    db: AsyncSession,
    iid: int,
    source: str,
    external_id: str,
    barcode: str | None,
    isbn: str | None,
    sku: str | None,
    billing: tuple[CreatorEvidence, ...] = (),
) -> None:
    facts = codes(barcode, isbn, sku, typed_upc=source in ("locg", "metron_api"))
    # Metron and Comic Vine bill cover work for an entire issue family.
    # Only LOCG's dedicated, non-story cover section identifies its base cover.
    roster = (
        tuple(c for c in billing if c.scope == "cover" and not c.content_external_id)
        if source == "locg"
        else ()
    )
    if not facts and not roster:
        return
    namespace = "locg" if source == "locg" else MetadataSource(source).identity_namespace.value
    key = await db.scalar(
        select(Source.id)
        .join_from(Source, Link)
        .where(
            Link.issue_id == iid,
            Link.external_id == external_id,
            Link.identity_namespace == namespace,
            Link.verification_state == "verified",
        )
    )
    if key is not None:
        await save_codes(db, {(key, source): facts})
        await save_credits(db, {(key, source): roster})


async def record_gcd(
    db: AsyncSession, iid: int, base: str, credits: dict[str, tuple[CreatorEvidence, ...]]
) -> None:
    if not credits:
        return
    records = await db.execute(
        select(Source.id, Listing.external_id)
        .select_from(Source)
        .outerjoin(Listing, Source.listing_id == Listing.id)
        .join(Link, (Link.id == Source.identity_id) | (Link.id == Listing.identity_id))
        .where(
            Link.issue_id == iid,
            Link.external_id == base,
            Link.identity_namespace == "gcd",
            Link.verification_state == "verified",
            (Source.identity_id.is_not(None)) | (Listing.source == "gcd_local"),
        )
    )
    await save_credits(
        db,
        {
            (key, "gcd_local"): credits[external or base]
            for key, external in records
            if (external or base) in credits
        },
    )
