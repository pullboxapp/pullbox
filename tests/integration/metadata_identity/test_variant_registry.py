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


async def test_reordered_cover_joins_when_verified_billing_arrives_and_undoes_on_unlink(linked):
    from pullbox.models import IssueVariantCredit, IssueVariantIdentifier, IssueVariantSource
    from pullbox.schemas.creator import billing
    from pullbox.services.variant_facts import record_gcd
    from pullbox.services.variant_registry import synchronize

    factory, _, iid, *_ = linked
    local = CatalogCover(
        external_id="9004",
        category="other",
        name="Black & White Cover E - Ryan Ottley",
        barcode="70985300055600251",
    )
    locg = CatalogCover(
        external_id="6632510",
        category="incentive",
        name="Capes #2 Cover E 1:50 Ryan Ottley Black & White Variant",
        designation="E",
        ratio="1:50",
    )
    async with factory.begin() as db:
        await save_cover_listings(db, iid, "gcd_local", "9000", (local,))
        await save_cover_listings(db, iid, "gcd_api_v2", "9000", (local,))
        await save_cover_listings(db, iid, "locg", "4149670", (locg,))
        credit = billing(302, "Ryan Ottley", "Penciller", scope="cover", content="22")
        await record_gcd(db, iid, "9000", {"9001": credit})
        assert len(await variant_artwork.variants(db, iid)) == 4
        code = await db.scalar(
            select(IssueVariantIdentifier.id).where(
                IssueVariantIdentifier.literal == local.barcode,
                IssueVariantIdentifier.source == "gcd_local",
            )
        )
        assert code
        await record_gcd(db, iid, "9000", {"9004": credit})
        views = await variant_artwork.variants(db, iid)
        assert len(views) == 3
        (merged,) = [v for v in views if len(v.sources) == 3]
        assert merged.variant_id
        assert {s.name for s in merged.sources} == {local.name, locg.name}
        assert await db.scalar(
            select(IssueVariantCredit.id)
            .join(IssueVariantSource)
            .where(IssueVariantSource.variant_id == merged.variant_id)
        )
        assert (
            await db.scalar(
                select(IssueVariantSource.variant_id)
                .join(IssueVariantIdentifier)
                .where(IssueVariantIdentifier.id == code)
            )
            == merged.variant_id
        )
        before = await snapshot(db, iid)
        await synchronize(db, [iid])
        assert await snapshot(db, iid) == before
        await db.execute(delete(IssueCoverListing).where(IssueCoverListing.source == "gcd_local"))
        await synchronize(db, [iid])
        assert len(await variant_artwork.variants(db, iid)) == 4


async def test_backfill_rechecks_previously_indexed_print_and_designation_once(linked):
    from pullbox.models import IssueVariant
    from pullbox.services.variant_registry import backfill

    factory, _, iid, *_ = linked
    async with factory.begin() as db:
        await save_cover_listings(
            db,
            iid,
            "gcd_local",
            "9000",
            (
                CatalogCover(external_id="9004", name="Second Print", category="other"),
                CatalogCover(external_id="9005", name="Noah Bailey - Cover E", category="other"),
            ),
        )
        await db.execute(
            update(IssueVariant)
            .where(IssueVariant.name.in_(["Second Print", "Noah Bailey - Cover E"]))
            .values(printing=None, is_reprint=False, designation=None)
        )
    await backfill(factory)
    async with factory() as db:
        rows = {v.name: v for v in await db.scalars(select(IssueVariant))}
        assert rows["Second Print"].printing == 2 and rows["Second Print"].is_reprint
        assert rows["Noah Bailey - Cover E"].designation == "E"
        first = await snapshot(db, iid)
    assert await backfill(factory) == 0
    async with factory() as db:
        assert await snapshot(db, iid) == first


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
        split_key = next(r.variant_key for r in remaining if r.id == shared.id)
        assert split_key != shared.variant_key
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
        merged_key = next(r.variant_key for r in restored if r.id == shared.id)
        assert merged_key not in {split_key, shared.variant_key}
        await db.execute(delete(Link).where(Link.identity_namespace == "locg"))
        await synchronize(db, [iid])
        assert {r.variant_key for r in await snapshot(db, iid)} == {"primary", merged_key}
        await db.execute(delete(Issue).where(Issue.id == iid))
        assert not await snapshot(db, iid)
