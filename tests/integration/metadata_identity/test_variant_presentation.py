"""One saved cover name, one provider reference per identity and one billing per role."""

from dataclasses import asdict
from unittest.mock import AsyncMock

from sqlalchemy import func, select, update

from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import IssueCoverListing, IssueVariant, IssueVariantCredit
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.schemas.creator import billing
from pullbox.schemas.metadata_sources import CatalogCover, LocgPriority, MetadataDomain
from pullbox.services import file_variants, metadata_sources, variant_artwork, variant_registry
from pullbox.services.metadata_cover_listings import save_cover_listings
from pullbox.services.variant_facts import record_gcd, record_primary
from pullbox.utilities.export_catalog import export_records
from tests.integration.metadata_identity import test_file_variants
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)

linked = test_file_variants.linked
digital = test_file_variants.digital


def priorities(monkeypatch):
    policies = [
        metadata_sources.default_policy(source).model_copy(
            update={"enabled": True, "priority": rank}
        )
        for source, rank in ((MetadataSource.GCD_LOCAL, 10), (MetadataSource.METRON_API, 20))
    ]
    policies[0].locg_priority = LocgPriority(
        priority=30, domain_priorities={MetadataDomain.CORE: 5, MetadataDomain.ARTWORK: 50}
    )
    monkeypatch.setattr(metadata_sources, "read_source_policies", AsyncMock(return_value=policies))
    return policies


async def test_core_order_adopts_names_only_on_write_without_changing_file_or_cache(
    digital, monkeypatch
):
    db, iid, file = digital
    policies = priorities(monkeypatch)
    review = await file_variants.review(db, iid, file.id)
    selected = next(o for o in review.options if "Momoko" in o.name)
    await file_variants.choose(db, iid, file.id, review.revision, str(selected.id))
    before = await file_variants.reading_cover_keys(db, {iid})
    await variant_registry.synchronize(db, [iid])

    async def check(name):
        assert (
            await db.scalar(select(IssueVariant.name).where(IssueVariant.id == selected.id)) == name
        )
        view = next(
            v for v in await variant_artwork.variants(db, iid) if v.variant_id == selected.id
        )
        assert view.name == name
        assert len(view.sources) == 4
        assert (await file_variants.review(db, iid, file.id)).name == name
        assert await file_variants.reading_cover_keys(db, {iid}) == before
        (data,) = await export_records(db, ["variants", "digital_cover"], "files")
        assert data["digital_cover"]["status"] == "manual"
        assert data["digital_cover"]["name"] == name
        assert name in {v["name"] for v in data["variants"]}

    await check("Omega #1 Peach Momoko Variant")
    policies[1].domain_priorities = {MetadataDomain.CORE: 1}
    await check("Omega #1 Peach Momoko Variant")
    # Even an unchanged listing is a fresh acceptance boundary.
    await db.execute(
        update(IssueCoverListing)
        .where(IssueCoverListing.source == "gcd_local")
        .values(listing_key="id:9001")
    )
    await save_cover_listings(
        db,
        iid,
        "gcd_local",
        "9000",
        (
            CatalogCover(
                name="Peach Momoko Cover",
                external_id="9001",
                category="other",
                barcode="75960620427400141",
            ),
        ),
    )
    await check("Momoko Variant")
    policies[1].enabled = False
    monkeypatch.setattr("pullbox.core.metadata_proxy._locg_enabled", False)
    await variant_registry.synchronize(db, [iid])
    await check("Peach Momoko Cover")


async def add_designation_for_startup_check(db, iid):
    await save_cover_listings(
        db,
        iid,
        "gcd_local",
        "9000",
        (CatalogCover(external_id="9005", name="Noah Bailey - Cover E", category="other"),),
    )


async def test_name_upgrade_is_once_and_never_overwrites_unattributed_text(linked, monkeypatch):
    factory, _, iid, *_ = linked
    policies = priorities(monkeypatch)
    async with factory.begin() as db:
        await add_designation_for_startup_check(db, iid)
        await db.execute(
            update(IssueVariant)
            .where(IssueVariant.name.contains("Momoko"))
            .values(name="Peach Momoko Cover")
        )
        await db.execute(
            update(IssueVariant)
            .where(IssueVariant.name.contains("Alternate Artist"))
            .values(name="Local label")
        )
    await variant_registry.backfill(factory)
    policies[0].locg_priority = None
    await variant_registry.backfill(factory)
    async with factory() as db:
        assert set(
            await db.scalars(select(IssueVariant.name).where(IssueVariant.issue_id == iid))
        ) == {"Cover A", "Noah Bailey - Cover E", "Omega #1 Peach Momoko Variant", "Local label"}


async def test_startup_split_does_not_copy_the_preferred_label_to_a_different_cover(
    linked, monkeypatch
):
    factory, _, iid, *_ = linked
    priorities(monkeypatch)
    async with factory.begin() as db:
        await add_designation_for_startup_check(db, iid)
        # The preferred LOCG observation now has a conflicting barcode.
        await db.execute(
            update(IssueCoverListing)
            .where(IssueCoverListing.external_id == "6632505")
            .values(barcode="75960620427400121")
        )
    await variant_registry.reconcile_labels(factory)
    async with factory() as db:
        views = await variant_artwork.variants(db, iid)
        assert len(views) == 4
        assert all(v.variant_id and v.name in {s.name for s in v.sources} for v in views)


async def test_credits_and_provider_refs_collapse_without_discarding_proofs(linked):
    factory, _, iid, *_ = linked
    async with factory.begin() as db:
        await variant_registry.synchronize(db, [iid])
        entries = tuple(
            credit
            for person, role, rid in (
                (21, "Painting", 2),
                (21, "Painting", 3),
                (21, "Painting", 4),
                (21, "Letterer", 5),
                (22, "Painting", 6),
            )
            for credit in billing(
                person, "Same Name", role, role_id=rid, scope="cover", content="101"
            )
        )
        await record_gcd(db, iid, "9000", {"9001": entries, "9000": entries})
        await record_primary(db, iid, "locg", "4149670", "75960620427400111", None, None)
        await record_primary(db, iid, "gcd_local", "9000", "75960620427400121", None, None)
        views = await variant_artwork.variants(db, iid)
        view = next(v for v in views if len(v.sources) == 4)
        rows = await export_records(db, ["variants"], "issues")
        covers = next(row["variants"] for row in rows if len(row["variants"]) == 3)
        alternate = next(v for v in covers if v["name"] == view.name)
        assert alternate["providers"] == [
            {"provider": "gcd", "external_id": "9001"},
            {"provider": "locg", "external_id": "6632505"},
            {"provider": "metron", "external_id": None},
        ]
        assert alternate["credits"] == [asdict(c) for c in view.credits]
        assert covers[0]["credits"] == alternate["credits"]
        assert [c.role for c in view.credits] == ["painting", "letterer", "painting"]
        assert len({c.profile_id for c in view.credits}) == 2
        assert len(covers[0]["identifiers"]) == 2
        assert all(c["confidence"] == "conflicting" for c in covers[0]["identifiers"])
        assert await db.scalar(select(func.count()).select_from(IssueVariantCredit)) == 10


async def test_export_omits_unverified_primary_credits_when_other_links_remain(linked):
    factory, _, iid, *_ = linked
    async with factory.begin() as db:
        await variant_registry.synchronize(db, [iid])
        entries = billing(21, "Artist", "Painting", role_id=2, scope="cover", content="101")
        await record_gcd(db, iid, "9000", {"9000": entries})
        await db.execute(
            update(IssueExternalIdentity)
            .where(
                IssueExternalIdentity.issue_id == iid,
                IssueExternalIdentity.identity_namespace == "gcd",
            )
            .values(verification_state="stale")
        )
        rows = await export_records(db, ["variants"], "issues")
        primaries = [v for row in rows for v in row["variants"] if v["category"] == "primary"]
        assert primaries and not any(v["credits"] for v in primaries)
