"""A paused provider can still use complete, fresh catalog pages on either database."""

from datetime import date
from unittest.mock import AsyncMock

from sqlalchemy import select

from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.providers.metadata.locg import CatalogPage, LocgDiscovery, Publication, SeriesHit
from pullbox.services.locg_cache import LocgStore
from pullbox.services.locg_issue_linking import check_series_issues


async def test_complete_cached_catalog_links_only_unambiguous_siblings(identity_probe_db):
    _, factory, _ = identity_probe_db
    day = date(2026, 3, 11)
    async with factory.begin() as db:
        series = Series(title="Example", sort_title="example")
        db.add(series)
        await db.flush()
        sid = series.id
        db.add(
            SeriesExternalIdentity(
                series_id=sid,
                identity_namespace="locg",
                external_id="43",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        issues = [
            Issue(series_id=sid, issue_number=n, issue_number_text=str(n), store_date=day)
            for n in (1, 2, 3)
        ]
        db.add_all(issues)
        await db.flush()
        ids = [issue.id for issue in issues]
    store = LocgStore(factory)
    await store.save_page(
        CatalogPage(
            series_id=43,
            offset=0,
            total=4,
            more=True,
            items=(
                Publication(id=71, title="Example #1", store_date=day, slug="example-1"),
                Publication(id=72, title="Example #2", store_date=day, slug="example-2"),
            ),
        ),
        "same-generation",
    )
    await store.save_page(
        CatalogPage(
            series_id=43,
            offset=2,
            total=4,
            items=(
                Publication(id=73, title="Example #02", store_date=day, slug="example-02"),
                Publication(id=74, title="Example #3", year=2026, slug="example-3"),
            ),
        ),
        "same-generation",
    )
    started = await store.reserve("Catalog")
    await store.finish(started, 403, hold=True)
    previous = await store.diagnostics()
    reader = AsyncMock()
    discovery = LocgDiscovery(reader, store=LocgStore(factory))
    async with factory() as db:
        result = await check_series_issues(db, discovery, sid, SeriesHit(id=43, title="Example"))
    assert result["issue_links"] == dict(
        linked=1, unmatched=2, examples=["2", "3"], unavailable=False
    )
    async with factory() as db:
        link = (await db.scalars(select(IssueExternalIdentity))).one()
        assert link.issue_id == ids[0] and link.external_id == "71"
        assert link.resource_url == "https://leagueofcomicgeeks.com/comic/71/example-1"
    assert not reader.mock_calls
    current = await store.diagnostics()
    assert current.hold == previous.hold and current.used == previous.used == 1
    assert current.cache_hits == previous.cache_hits + 2
