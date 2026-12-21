"""The cover registry retains evidence without claiming an owned edition."""

from sqlalchemy import delete, select, update

from pullbox.models import Issue, IssueCoverListing, IssueEdition
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.schemas.metadata_sources import CatalogCover
from pullbox.services import variant_artwork
from pullbox.services.metadata_cover_listings import save_cover_listings
from tests.integration.metadata_identity import test_variant_artwork
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)

linked = test_variant_artwork.linked


async def test_variant_registry_provisional_issue_has_no_invented_source(linked):
    factory, sid, *_ = linked
    async with factory.begin() as db:
        issue = Issue(series_id=sid, issue_number=23, issue_number_text="23")
        db.add(issue)
        await db.flush()
        (primary,) = await snapshot(db, issue.id)
        assert (primary.variant_key, primary.name) == ("primary", "Cover A")
        assert primary.identity_id is primary.listing_id is None


async def snapshot(db, iid):
    from pullbox.models import IssueVariant as Variant
    from pullbox.models import IssueVariantSource as Source

    return (
        await db.execute(
            select(
                Variant.id,
                Variant.variant_key,
                Variant.name,
                Source.id,
                Source.identity_id,
                Source.listing_id,
            )
            .outerjoin(Source, Source.variant_id == Variant.id)
            .where(Variant.issue_id == iid)
            .order_by(Variant.id, Source.id)
        )
    ).all()


async def test_variant_registry_backfill_and_refresh(linked):
    from pullbox.models import IssueVariant as Variant
    from pullbox.services.variant_registry import backfill, synchronize

    factory, _, iid, *_ = linked
    async with factory.begin() as db:
        # Simulate upgrading an existing pre-registry issue.
        await db.execute(delete(Variant).where(Variant.issue_id == iid))
    assert await backfill(factory) >= 1
    assert await backfill(factory) == 0
    async with factory.begin() as db:
        initial = await snapshot(db, iid)
        assert len({r.id for r in initial}) == 3
        primary = [r for r in initial if r.variant_key == "primary"]
        assert {r.name for r in primary} == {"Cover A"}
        assert {r.identity_id for r in primary} == set(
            await db.scalars(select(Link.id).where(Link.issue_id == iid))
        )
        assert len([r for r in initial if r.listing_id]) == 5
        assert {v.variant_id for v in await variant_artwork.variants(db, iid)} == {
            r.id for r in initial if r.listing_id
        }
        await synchronize(db, [iid, iid])
        assert await snapshot(db, iid) == initial
        cover = CatalogCover(
            external_id="6632507",
            category="reprint",
            name="Omega #1 2nd Printing Cover B 1:25 Foil Virgin Variant",
            printing="2nd Printing",
            designation="B",
            ratio="1:25",
        )
        await save_cover_listings(db, iid, "locg", "4149670", (cover,))
        row = (await db.scalars(select(Variant).where(Variant.is_reprint))).one()
        assert (row.printing, row.designation, row.ratio) == (2, "B", "1:25")
        assert (row.finish, row.treatment) == ("foil", "virgin")
        after = await snapshot(db, iid)
        assert len(after) == len(initial) + 1
        await save_cover_listings(db, iid, "locg", "4149670", (cover,))
        assert await snapshot(db, iid) == after
        assert not await db.scalar(select(IssueEdition.id))


async def test_variant_registry_retains_surviving_evidence_and_drops_orphans(linked):
    from pullbox.services.variant_registry import synchronize

    factory, _, iid, *_ = linked
    async with factory.begin() as db:
        await synchronize(db, [iid])
        initial = await snapshot(db, iid)
        shared = next(r for r in initial if r.listing_id)
        await db.execute(
            update(Link).where(Link.identity_namespace == "gcd").values(verification_state="stale")
        )
        await synchronize(db, [iid])
        remaining = await snapshot(db, iid)
        assert len(remaining) == len(initial) - 3
        # GCD supplied the only bridge between Metron's UPC and LOCG's caption.
        assert len([r for r in remaining if r.id == shared.id]) == 1
        assert len({r.id for r in remaining if r.listing_id}) == 3
        assert await db.scalar(
            select(IssueCoverListing.id).where(IssueCoverListing.id == shared.listing_id)
        )
        await db.execute(
            update(Link)
            .where(Link.identity_namespace == "gcd")
            .values(verification_state="verified")
        )
        await synchronize(db, [iid])
        restored = await snapshot(db, iid)
        assert {r.id for r in restored} == {r.id for r in initial}
        assert len([r for r in restored if r.id == shared.id]) == 4
        await db.execute(delete(Link).where(Link.identity_namespace == "locg"))
        await synchronize(db, [iid])
        assert {r.variant_key for r in await snapshot(db, iid)} == {"primary", shared.variant_key}
        await db.execute(delete(Issue).where(Issue.id == iid))
        assert not await snapshot(db, iid)
