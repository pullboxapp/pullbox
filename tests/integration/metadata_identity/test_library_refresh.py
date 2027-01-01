"""Bulk Refresh uses verified evidence and changes only the reviewed library fields."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.providers.metadata.sources import GcdLocalSource
from pullbox.schemas.metadata_sources import (
    MetadataFetch,
    ProviderIssueRead,
    ProviderSeriesRead,
    SourceStatus,
)
from pullbox.services.metadata_enrichment import (
    EnrichmentCatalog,
    EnrichmentFields,
    preview_series_enrichment,
    save_reviewed_enrichment,
)


async def test_library_refresh_groups_and_stale_approval(identity_probe_db, monkeypatch):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series = Series(title="Library", sort_title="library")
        db.add(series)
        await db.flush()
        member = Issue(series_id=series.id, issue_number=1, issue_number_text="1", title="Preserve")
        db.add(member)
        await db.flush()
        sid, iid = series.id, member.id
        attrs = dict(
            identity_namespace="gcd", verification_state="verified", evidence_kind="user_selection"
        )
        db.add(SeriesExternalIdentity(series_id=sid, external_id="50", **attrs))
        db.add(IssueExternalIdentity(issue_id=iid, external_id="501", **attrs))
        db.add(
            MetadataSourceConfig(
                source="gcd_local",
                enabled=True,
                priority=5,
                settings={"database_path": "/catalog/gcd.db"},
            )
        )
    monkeypatch.setattr(
        "pullbox.services.gcd_local_activation.active_snapshot",
        AsyncMock(return_value=SimpleNamespace(path="/catalog/gcd.db")),
    )
    source = MetadataSource.GCD_LOCAL
    meta = dict(source=source, identity_namespace=IdentityNamespace.GCD)

    async def detail(self, identifier, **kw):
        return MetadataFetch(
            status=SourceStatus.OK,
            data=ProviderIssueRead(
                **meta,
                external_id="501",
                series_external_id="50",
                issue_number_text="1",
                title="Ignore",
                publication_date_choice="December 2009",
                indicia_publisher="Proof",
                cover_brands=("Pine",),
                publication_frequency="once a month",
                keyword_choices=("mystery",),
            ),
        )

    async def parent(self, identifier, **kw):
        return MetadataFetch(
            status=SourceStatus.OK,
            data=ProviderSeriesRead(
                **meta,
                external_id="50",
                title="New",
                issue_count=52,
                publication_choices={"country": "United States"},
            ),
        )

    monkeypatch.setattr(GcdLocalSource, "issue", detail)
    monkeypatch.setattr(GcdLocalSource, "series", parent)

    async def preview(db):
        return await preview_series_enrichment(
            db,
            sid,
            fields=EnrichmentFields.parse("publication", mode="missing"),
            catalog=EnrichmentCatalog.GCD,
        )

    async with factory() as db:
        before = await preview(db)
        keys = {p.key for rec in before.records for p in rec.proposals}
        assert {
            "country",
            "indicia_publisher",
            "cover_brands",
            "publication_frequency",
            "publication_date",
        } <= keys
        assert "issue_count" not in keys and "title" not in keys
        async with factory.begin() as other:
            (await other.get(Issue, iid)).notes = "New edit"
        with pytest.raises(ValueError, match="changed"):
            await save_reviewed_enrichment(db, before)
        await db.rollback()
        current = await preview(db)
        await save_reviewed_enrichment(db, current)
        await db.commit()
    async with factory() as db:
        obj = await db.get(Issue, iid)
        assert obj.publication_frequency == "Monthly" and obj.publication_date == "December 2009"
        assert (
            obj.indicia_publisher == "Proof" and obj.notes == "New edit" and obj.title == "Preserve"
        )
        s = await db.get(Series, sid)
        assert s.country == "US" and s.title == "Library" and s.issue_count != 52
        assert not (await preview(db)).proposal_count
