"""Cached library enrichment only uses the exact verified issue and parent pair."""

from datetime import UTC, date, datetime

from sqlalchemy import select

from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.providers.metadata.locg import CatalogPage, IssueDetails, Publication
from pullbox.services.locg_cache import LocgStore
from pullbox.services.metadata_credits import read_issue_credits
from pullbox.services.metadata_enrichment import (
    EnrichmentCatalog,
    EnrichmentFields,
    preview_series_enrichment,
    save_reviewed_enrichment,
)


async def test_cached_siblings_during_hold(identity_probe_db, monkeypatch):
    _, factory, _ = identity_probe_db
    monkeypatch.setattr("pullbox.services.metadata_enrichment.locg_cache_enabled", lambda: True)
    async with factory.begin() as db:
        series = Series(title="Monthly", sort_title="monthly")
        db.add(series)
        await db.flush()
        sid = series.id
        attrs = dict(identity_namespace="locg", evidence_kind="user_selection")
        db.add(
            SeriesExternalIdentity(
                series_id=sid, external_id="70", verification_state="verified", **attrs
            )
        )
        for number in (1, 2, 3):
            issue = Issue(series_id=sid, issue_number=number, issue_number_text=str(number))
            db.add(issue)
            await db.flush()
            db.add(
                IssueExternalIdentity(
                    issue_id=issue.id,
                    external_id=str(number + 700),
                    verification_state="stale" if number == 3 else "verified",
                    **attrs,
                )
            )
    store = LocgStore(factory)
    rows = tuple(
        Publication(
            id=700 + n, title=f"Monthly #{n}", slug=f"monthly-{n}", store_date=date(2025, n, 1)
        )
        for n in (1, 2, 3)
    )
    await store.save_page(CatalogPage(series_id=70, offset=0, total=3, items=rows), "active")
    for n, row in enumerate(rows, 1):
        detail = IssueDetails(
            story_titles=("A Story",),
            upc="75960621641300111",
            page_count=20 + n,
            credits=[{"name": "A. Writer", "role": "Writer"}],
        )
        await store.save_detail(70, row, detail, datetime.now(UTC))
    await store.finish(await store.reserve("Catalog"), 403, hold=True)
    before = await store.diagnostics()
    assert before.hold
    async with factory() as db:
        preview = await preview_series_enrichment(db, sid, catalog=EnrichmentCatalog.LOCAL_CACHED)
        assert preview.proposal_count == 6
        await save_reviewed_enrichment(db, preview)
        await db.commit()
    async with factory() as db:
        saved = await db.execute(
            select(Issue.page_count, Issue.store_date)
            .where(Issue.series_id == sid)
            .order_by(Issue.issue_number)
        )
        assert saved.all() == [(21, date(2025, 1, 1)), (22, date(2025, 2, 1)), (None, None)]
        ids = list(
            await db.scalars(
                select(Issue.id).where(Issue.series_id == sid).order_by(Issue.issue_number)
            )
        )
        credits = await read_issue_credits(db, ids)
        assert credits == {pk: detail.credits for pk in ids[:2]}
    async with factory() as db:
        preview = await preview_series_enrichment(
            db,
            sid,
            fields=EnrichmentFields.parse("stories,codes", mode="missing"),
            catalog=EnrichmentCatalog.LOCAL_CACHED,
        )
        # The uncorroborated printing and the stale identity must not be promoted.
        assert [
            (r.library_target, p.key, p.value) for r in preview.records for p in r.proposals
        ] == [(pk, "story_titles", "A Story") for pk in ids[:2]]
        await save_reviewed_enrichment(db, preview)
        await db.commit()
        again = await preview_series_enrichment(
            db, sid, fields=preview.fields, catalog=preview.catalog
        )
        assert not again.proposal_count
    assert await store.diagnostics() == before
