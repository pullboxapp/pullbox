"""Exact issue cache binding, derived title provenance and field-only application."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.series import SeriesType
from pullbox.providers.metadata.locg import IssueDetails, Publication
from pullbox.schemas.metadata_catalog import LocgContent
from pullbox.services.editor_observations import issue_bindings
from pullbox.services.locg_cache import LocgStore
from pullbox.services.metadata_enrichment import (
    EnrichmentCatalog,
    EnrichmentFields,
    preview_series_enrichment,
    save_reviewed_enrichment,
)


@pytest.mark.parametrize("kind", [SeriesType.STANDARD, SeriesType.ONE_SHOT])
@pytest.mark.parametrize("stale", [False, True])
async def test_cached_title_only_and_exact_link(identity_probe_db, monkeypatch, kind, stale):
    _, factory, _ = identity_probe_db
    monkeypatch.setattr("pullbox.services.metadata_enrichment.locg_cache_enabled", lambda: True)
    async with factory.begin() as db:
        series = Series(title="Book", sort_title="book", series_type=kind)
        db.add(series)
        await db.flush()
        issue = Issue(series_id=series.id, issue_number=1, issue_number_text="1")
        db.add(issue)
        await db.flush()
        sid, iid = series.id, issue.id
        attrs = dict(
            identity_namespace="locg", verification_state="verified", evidence_kind="user_selection"
        )
        db.add(SeriesExternalIdentity(series_id=sid, external_id="70", **attrs))
        link = IssueExternalIdentity(issue_id=iid, external_id="701", **attrs)
        db.add(link)
        await db.flush()
        binding = (await issue_bindings(db, iid, sid))[IdentityNamespace.LOCG]
        if stale:
            link.revision += 1
    store = LocgStore(factory)
    story = LocgContent(
        external_id="21",
        content_type="Story",
        content_kind="story",
        title="Inside",
        title_inferred=False,
        sequence_number=1,
        page_count_uncertain=False,
    )
    row = Publication(id=701, title="Book #1", slug="book-1")
    await store.save_detail(
        70, row, IssueDetails(contents=(story,), page_count=32), datetime.now(UTC), binding
    )
    async with factory() as db:
        preview = await preview_series_enrichment(
            db,
            sid,
            target=iid,
            fields=EnrichmentFields.parse("titles"),
            catalog=EnrichmentCatalog.LOCAL_CACHED,
        )
        rec = preview.records[0]
        if stale:
            assert not rec.proposals and not rec.match_review
            assert rec.outcome == "needs_retrieval"
            return
        assert [p.key for p in rec.proposals] == ["title"]
        assert next(
            o for o in rec.write.snapshot.origins if o.field == "title"
        ).story_title_fallback
        await save_reviewed_enrichment(db, preview)
        await db.commit()
    async with factory() as db:
        saved = await db.get(Issue, iid)
        assert saved.title == "Inside" and saved.page_count is None
        assert list(await db.scalars(select(Issue.id))) == [iid]
        assert list(await db.scalars(select(IssueExternalIdentity.external_id))) == ["701"]
        again = await preview_series_enrichment(
            db,
            sid,
            target=iid,
            fields=EnrichmentFields.parse("titles"),
            catalog=EnrichmentCatalog.LOCAL_CACHED,
        )
        assert not again.proposal_count
        assert again.records[0].outcome == "unchanged"
        unsupported = await preview_series_enrichment(
            db,
            sid,
            target=iid,
            fields=EnrichmentFields.parse("ratings"),
            catalog=EnrichmentCatalog.LOCAL_CACHED,
        )
        assert not unsupported.proposal_count
        assert unsupported.records[0].outcome == "unchanged"
