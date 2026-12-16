"""The optional LOCG address hint follows identity ownership on both databases."""

from sqlalchemy import select

from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.providers.metadata.locg import CatalogPage, Publication, SeriesHit
from pullbox.services.locg_addresses import remember_addresses
from pullbox.services.locg_cache import LocgStore


async def test_address_batch_preserves_other_claims_and_rolls_back(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as session:
        series = Series(title="Example", sort_title="example")
        session.add(series)
        await session.flush()
        issues = [
            Issue(series_id=series.id, issue_number=n, issue_number_text=str(n))
            for n in range(1, 6)
        ]
        session.add_all(issues)
        await session.flush()
        addresses = []
        for index, issue in enumerate(issues, 1):
            session.add(
                IssueExternalIdentity(
                    issue_id=issue.id,
                    identity_namespace="metron" if index == 4 else "locg",
                    verification_state="stale" if index == 3 else "verified",
                    external_id=str(index),
                    evidence_kind="user_selection",
                )
            )
            addresses.append((issue.id, 10 if index == 5 else index, f"book-{index}"))
    statement = select(IssueExternalIdentity.resource_url).order_by(
        IssueExternalIdentity.external_id
    )
    async with factory() as session:
        await remember_addresses(session, addresses)
        await session.rollback()
        assert list(await session.scalars(statement)) == [None] * 5
    async with factory.begin() as session:
        await remember_addresses(session, addresses)
        await remember_addresses(session, [(addresses[0][0], 1, "replacement")])
        assert list(await session.scalars(statement)) == [
            "https://leagueofcomicgeeks.com/comic/1/book-1",
            "https://leagueofcomicgeeks.com/comic/2/book-2",
            None,
            None,
            None,
        ]


async def test_cache_and_budget_survive_reader_recreation(identity_probe_db):
    _, factory, _ = identity_probe_db
    store = LocgStore(factory)
    hit = Publication(id=71, title="Example #1", slug="example-1")
    page = CatalogPage(series_id=43, offset=0, items=(hit,), total=1)
    await store.save_page(page, "first")
    started = await store.reserve("Catalog")
    await store.finish(started, 403, hold=True)
    reopened = LocgStore(factory)
    state = await reopened.diagnostics()
    assert state.hold and state.used == 1 and state.last_status == 403
    assert await reopened.locator(SeriesHit(id=43, title="Example"), "1", "71") == hit
    assert await reopened.locator(SeriesHit(id=43, title="Example"), "2", "71") is None
