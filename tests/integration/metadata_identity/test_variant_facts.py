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


async def test_export_keeps_credits_and_identifier_confidence_on_the_cover(linked):
    from pullbox.services.variant_facts import record_gcd, record_primary
    from pullbox.utilities.export_catalog import export_records

    factory, _, iid, *_ = linked
    async with factory.begin() as db:
        await synchronize(db, [iid])
        await record_gcd(
            db,
            iid,
            "9000",
            {"9001": billing(92, "Artist", "Penciller", scope="cover", content="110")},
        )
        await record_primary(db, iid, "locg", "4149670", "75960620427400141", None, None)
        results = await export_records(db, ["variants", "creators"], "issues")
        row = next(r for r in results if any(v["credits"] for v in r["variants"]))
        (cover,) = [v for v in row["variants"] if v["credits"]]
        assert cover["credits"][0]["name"] == "Artist"
        assert cover["credits"][0]["source"] == "gcd_local"
        assert not any(c["name"] == "Artist" for c in row["creators"])
        codes = [c for v in row["variants"] for c in v["identifiers"]]
        assert len(codes) == 2
        assert all(c["confidence"] == "shared" and c["supplement"] == "00141" for c in codes)


async def test_identifier_confidence_tracks_primary_sharing_and_provider_disagreement(linked):
    from pullbox.services.variant_artwork import variants
    from pullbox.services.variant_confidence import identifier_confidence
    from pullbox.services.variant_facts import record_primary

    factory, _, iid, *_ = linked
    async with factory.begin() as db:
        await synchronize(db, [iid])
        vid = (await variants(db, iid))[0].variant_id
        first = await identifier_confidence(db, iid)
        assert set(first) == {vid}
        (code,) = first[vid]
        assert (code.normalized, code.supplement) == ("759606204274", "00141")
        assert code.sources == ("gcd_api_v2", "gcd_local", "metron_api")
        assert code.confidence == "corroborated"
        await record_primary(db, iid, "locg", "4149670", "75960620427400141", None, None)
        shared = await identifier_confidence(db, iid)
        assert len(shared) == 2
        assert {r.confidence for group in shared.values() for r in group} == {"shared"}
        assert (await variants(db, iid))[0].identifiers == shared[vid]

        await record_primary(db, iid, "gcd_local", "9000", "75960620427400111", None, None)
        changed = await identifier_confidence(db, iid)
        primary = next(k for k in changed if k != vid)
        assert [c.confidence for c in changed[primary]] == ["conflicting", "conflicting"]
        assert changed[vid][0].confidence == "shared"
        await db.execute(delete(Link).where(Link.identity_namespace == "locg"))
        await synchronize(db, [iid])
        current = await identifier_confidence(db, iid)
        assert current[primary][0].confidence == "single_source"
        assert current[vid][0].confidence == "corroborated"


async def test_identifier_confidence_counts_namespaces_not_feeds_or_partial_codes(linked):
    from pullbox.services.variant_confidence import identifier_confidence
    from pullbox.services.variant_facts import record_primary

    factory, _, iid, *_ = linked
    async with factory.begin() as db:
        await db.execute(delete(Link).where(Link.identity_namespace == "metron"))
        await synchronize(db, [iid])
        await record_primary(db, iid, "locg", "4149670", "759606204274", None, None)
        results = await identifier_confidence(db, iid)
        assert {r.supplement: r.confidence for group in results.values() for r in group} == {
            "00141": "single_source",
            None: "incomplete",
        }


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
