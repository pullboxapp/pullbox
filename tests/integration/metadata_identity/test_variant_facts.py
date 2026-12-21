"""Credited people and printed identifiers belong to a specific provider observation."""

from sqlalchemy import delete, select, update

from pullbox.models import CreatorCredit, CreatorProfile, IssueCoverListing
from pullbox.models import IssueVariantSource as Source
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.schemas.creator import billing
from pullbox.schemas.metadata_sources import CatalogCover
from pullbox.services.metadata_cover_listings import save_cover_listings
from pullbox.services.variant_registry import synchronize
from tests.integration.metadata_identity import test_variant_artwork
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)

linked = test_variant_artwork.linked


async def test_collection_indexes_specific_cover_and_unlink_retires_only_its_profiles(linked):
    from pullbox.models import IssueVariantCredit as Credit
    from pullbox.models import IssueVariantIdentifier as Code
    from pullbox.schemas.metadata_sources import ProviderIssueRead
    from pullbox.services.character_lifecycle import removing_links
    from pullbox.services.metadata_issue_collection import save_issue_catalog

    factory, _, iid, *_ = linked
    profile = ProviderIssueRead(
        source="gcd_local",
        identity_namespace="gcd",
        external_id="9000",
        series_external_id="2999",
        issue_number_text="1",
        alternate_covers=(
            CatalogCover(
                external_id="9004",
                name="2nd printing",
                category="reprint",
                isbn="978-0-306-40615-7",
            ),
        ),
        front_credits={
            "9004": billing(300, "Reprint Artist", "Penciller", scope="cover", content="20"),
            "9000": billing(301, "Original Artist", "Inker", scope="cover", content="21"),
            "9001": billing(302, "Interior Writer", "Writer", scope="story", content="22"),
        },
    )
    async with factory.begin() as db:
        await synchronize(db, [iid])
        for _ in range(2):
            await save_issue_catalog(db, iid, [profile])
        assert (
            await db.scalars(select(Credit.credited_as).order_by(Credit.credited_as))
        ).all() == ["Original Artist", "Reprint Artist"]
        assert (
            await db.scalar(select(Code.normalized).where(Code.scheme == "isbn")) == "9780306406157"
        )
        assert not await db.scalar(select(CreatorCredit.id))
        condition = Link.identity_namespace == "gcd"
        async with removing_links(db, select(Link.id).where(condition)):
            await db.execute(delete(Link).where(condition))
        assert not await db.scalar(
            select(CreatorProfile.id).where(CreatorProfile.namespace == "gcd")
        )
        assert not await db.scalar(select(Credit.id))
        assert not await db.scalar(select(Code.id).where(Code.scheme == "isbn"))
        assert await db.scalar(select(Code.id).where(Code.source == "metron_api"))


async def test_unavailable_local_dump_defers_only_dependent_cover_evidence(linked):
    from unittest.mock import AsyncMock

    from pullbox.models import IssueVariantIdentifier as Code
    from pullbox.schemas.metadata_sources import SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceError
    from pullbox.services.variant_backfill import _batch

    factory, _, iid, *_ = linked
    async with factory.begin() as db:
        await synchronize(db, [iid])
        await db.execute(delete(Code))
        ids = list(await db.scalars(select(Source.id)))
        local = AsyncMock()
        local.cover_facts.side_effect = MetadataSourceError(SourceStatus.UNAVAILABLE)
        await _batch(db, ids, local)
        assert await db.scalar(select(Code.id).where(Code.source == "metron_api"))
        remaining = (
            await db.scalars(
                select(IssueCoverListing.source)
                .join_from(Source, IssueCoverListing)
                .where(Source.indexed_at.is_(None))
            )
        ).all()
        assert remaining == ["gcd_local"]


async def test_variant_identifiers_follow_sources_without_changing_issue_credits(linked):
    from pullbox.models import IssueVariantCredit as Credit
    from pullbox.models import IssueVariantIdentifier as Code
    from pullbox.services.variant_facts import record_primary

    factory, _, iid, *_ = linked
    async with factory.begin() as db:
        await synchronize(db, [iid])
        locg = await db.scalar(select(Link.id).where(Link.identity_namespace == "locg"))
        await save_cover_listings(
            db,
            iid,
            "locg",
            "4149670",
            (
                CatalogCover(
                    external_id="8100",
                    name="Another printing",
                    category="reprint",
                    barcode="75960620427400142",
                    sku="TEST42",
                ),
            ),
        )
        for _ in range(2):
            await record_primary(
                db,
                iid,
                "locg",
                "4149670",
                "75960620427400111",
                None,
                None,
                billing(90, "Matt", "Cover Artist") + billing(92, "Bob", "Writer"),
            )
        await record_primary(db, iid, "locg", "4149670", "759606204274", None, None)
        await record_primary(
            db,
            iid,
            "locg",
            "91",
            "75960620427400131",
            None,
            None,
            billing(99, "Wrong", "Cover Artist"),
        )
        codes = (
            await db.execute(
                select(Source.variant_id, Code.normalized, Code.supplement).join_from(Source, Code)
            )
        ).all()
        assert sorted(c.supplement for c in codes if c.supplement) == [
            "00111",
            "00141",
            "00141",
            "00141",
            "00142",
        ]
        assert len({c.variant_id for c in codes}) == 3
        assert len(codes) == 6
        assert (await db.scalars(select(Credit.credited_as))).all() == ["Matt"]
        assert not await db.scalar(select(CreatorCredit.id))
        assert not await db.scalar(select(CreatorProfile.id).where(CreatorProfile.name == "Wrong"))
        await db.execute(delete(Link).where(Link.id == locg))
        assert not await db.scalar(select(Credit.id))
        assert not await db.scalar(select(Code.id).where(Code.source == "locg"))


async def test_variant_credits_survive_regrouping_and_do_not_become_interior_work(linked):
    from pullbox.models import IssueVariantCredit as Credit
    from pullbox.services.creator_registry import retire_profiles
    from pullbox.services.variant_facts import record_gcd

    factory, _, iid, *_ = linked
    async with factory.begin() as db:
        await synchronize(db, [iid])
        credits = billing(92, "Artist", "Penciller", scope="cover", content="110")
        for _ in range(2):
            await record_gcd(db, iid, "9000", {"9001": credits, "9999": credits})
        row = (await db.scalars(select(Credit))).one()
        assert not await retire_profiles(db, {row.profile_id})
        assert not await db.scalar(select(CreatorCredit.id))
        await db.execute(
            update(IssueCoverListing)
            .where(IssueCoverListing.source.in_(["gcd_local", "gcd_api_v2"]))
            .values(barcode="75960620427400121")
        )
        await synchronize(db, [iid])
        assert (await db.scalars(select(Credit.id))).all() == [row.id]
        assert await db.scalar(
            select(Source.id)
            .join(IssueCoverListing)
            .where(Source.id == row.source_id, IssueCoverListing.source == "gcd_local")
        )
