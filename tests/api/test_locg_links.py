"""Interactive LOCG links require a reviewed cached selection, never a number alone."""

import json
import os
import sys
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, call

import pytest
from sqlalchemy import select, update

from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus, IssueType
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueIdentityEvent,
    SeriesExternalIdentity,
)
from pullbox.models.series import SeriesType
from pullbox.models.whats_new import WhatsNewCacheKind, WhatsNewReleaseCache
from pullbox.providers.metadata.locg import (
    CatalogPage,
    LocgDiscovery,
    LocgPausedError,
    Publication,
    PublicationPage,
    SeriesHit,
    SeriesPage,
)
from pullbox.services.locg_cache import LocgStore
from tests.api.test_metadata_sources_api import csrf

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
pytest_plugins = ["conftest_security"]


@pytest.fixture
async def target(authenticated_client, sec_db, sec_app, monkeypatch):
    monkeypatch.setattr("pullbox.core.metadata_proxy._locg_enabled", True)
    async with sec_db.begin() as session:
        series = Series(title="Existing", sort_title="existing", year_start=2010)
        session.add(series)
        await session.flush()
        issue = Issue(
            series_id=series.id,
            issue_number=1,
            issue_number_text="1A",
            title="My title",
            status=IssueStatus.OWNED,
        )
        session.add(issue)
        await session.flush()
        sid, iid = series.id, issue.id
    reader = AsyncMock()
    reader.series.return_value = SeriesPage(
        items=(SeriesHit(id=42, title="Book", year=2010),), total=1
    )
    reader.catalog.side_effect = [
        CatalogPage(
            series_id=42,
            offset=0,
            items=(
                Publication(id=72, title="Book #1"),
                Publication(id=73, title="Book #1A", variant_of=72),
            ),
            total=3,
            more=True,
        ),
        CatalogPage(
            series_id=42,
            offset=2,
            items=(Publication(id=74, title="Book #1A", year=2011, slug="book-1a"),),
            total=3,
        ),
    ]
    sec_app.state.locg_discovery = LocgDiscovery(reader)
    return reader, f"/api/v1/series/{sid}/metadata-links", f"/api/v1/issues/{iid}/metadata-links"


async def post(client, url, **body):
    return await client.post(url + "/locg/" + body.pop("action"), json=body, headers=csrf(client))


async def reviewed(client, url, **choice):
    response = await post(client, url, action="preview", **choice)
    assert response.status_code == 200, response.text
    return dict(choice, fingerprint=response.json()["review"]["fingerprint"])


async def search(client, series):
    response = await post(client, series, action="search", query="Book")
    assert response.status_code == 200, response.text
    assert [r["external_id"] for r in response.json()["results"]] == ["42"]
    return await reviewed(client, series, external_id="42", query="Book")


async def available(client, url):
    response = await client.get(url)
    assert response.status_code == 200, response.text
    return "locg" in {r["source"] for r in response.json()["sources"]}


def release(**changes):
    return {
        "locg_series_id": 42,
        "series": {"locg_series_id": 42, "title": "Book"},
        "locg_issue_id": 74,
        "locg_url": "https://leagueofcomicgeeks.com/comic/74/book-1a",
        "title": "Book #1A",
        "issue_number": "1A",
        "store_date": "2011-02-09",
        "price": "3.99",
        "currency": "USD",
        **changes,
    }


@pytest.fixture
async def paused(target, sec_app, sec_db, authenticated_client):
    reader, series, issue = target
    choice = await search(authenticated_client, series)
    assert (await post(authenticated_client, series, action="confirm", **choice)).status_code == 200
    store = LocgStore(sec_db)
    started = await store.reserve("Issue details")
    await store.finish(started, 403, hold=True, challenge_confirmed=True)
    reader.reset_mock()
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=store)
    return reader, issue, store


async def seed_releases(db, *items, upcoming=False):
    now = datetime.now(UTC)
    group = {"issues": list(items)}
    async with db.begin() as session:
        session.add(
            WhatsNewReleaseCache(
                cache_kind=WhatsNewCacheKind.UPCOMING
                if upcoming
                else WhatsNewCacheKind.CURRENT_WEEK,
                cache_key="upcoming:all" if upcoming else "week:one",
                payload={"weeks": [group]} if upcoming else group,
                fetched_at=now,
                last_successful_refresh_at=now,
            )
        )


async def test_link_search_continuation_is_explicit_and_cached(
    target, authenticated_client, sec_app, sec_db
):
    reader, url, _ = target
    store = LocgStore(sec_db)
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=store)
    first = SeriesHit(id=42, title="Alpha")
    reader.series.return_value = SeriesPage(items=(first,), total=1, more=True)
    query = {"query": "Book", "action": "search"}
    data = (await post(authenticated_client, url, **query)).json()
    ticket = data["more_ticket"]
    reader.series.return_value = SeriesPage(items=(first,), total=1)
    bad = await post(authenticated_client, url, more_ticket=ticket, **query)
    assert bad.status_code == 409
    assert (await post(authenticated_client, url, **query)).json()["results"] == data["results"]
    reader.series.return_value = SeriesPage(items=(SeriesHit(id=50, title="Book"),), total=1)
    result = await post(authenticated_client, url, more_ticket=ticket, **query)
    assert [r["external_id"] for r in result.json()["results"]] == ["42", "50"]
    await reviewed(authenticated_client, url, query="Book", external_id="50")
    assert reader.series.await_args_list == [
        call("Book"),
        call("Book", offset=1),
        call("Book", offset=1),
    ]
    reader.reset_mock()
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=store)
    loaded = (await post(authenticated_client, url, **query)).json()
    replay = await post(authenticated_client, url, more_ticket=loaded["more_ticket"], **query)
    assert replay.json()["results"] == result.json()["results"]
    reader.series.assert_not_awaited()


async def test_more_series_slices_loaded_cards_independently_of_provider_offset(
    target, authenticated_client, sec_db
):
    reader, url, _ = target
    async with sec_db.begin() as db:
        await db.execute(update(Issue).values(store_date=date(2011, 2, 9)))
    await seed_releases(sec_db, series_release())
    first = tuple(SeriesHit(id=i, title=f"Title {i}") for i in range(1001, 2001))
    reader.series.side_effect = [
        SeriesPage(items=first, total=1000, more=True),
        SeriesPage(items=(SeriesHit(id=42, title="Existing"),), total=1),
    ]
    query = dict(action="search", query="Existing", limit=1000)
    start = (await post(authenticated_client, url, **query)).json()
    assert start["outcome"]["next_offset"] == 1000 and not start["more_ticket"]
    tail = (await post(authenticated_client, url, offset=1000, **query)).json()
    assert tail["results"][0]["external_id"] == "2000"
    reader.series.assert_awaited_once()
    end = await post(
        authenticated_client, url, offset=1000, more_ticket=tail["more_ticket"], **query
    )
    assert end.status_code == 200
    assert [r["external_id"] for r in end.json()["results"]] == ["42"]
    assert not end.json()["more_ticket"] and not end.json()["outcome"]["next_offset"]
    reader.series.assert_awaited_with("Existing", offset=1000)


def series_release(**changes):
    return release(
        **{
            "series": {
                "title": "Existing",
                "start_year": 2010,
                "locg_series_id": 42,
                "locg_url": "https://leagueofcomicgeeks.com/comics/series/42/existing",
            },
            "publisher": {"name": "Press"},
            "title": "Existing #1A",
            **changes,
        }
    )


@pytest.mark.parametrize("changed", [True, False])
async def test_cached_series_can_be_reviewed_but_must_be_rechecked(
    target, authenticated_client, sec_db, sec_app, changed
):
    reader, url, _ = target
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=LocgStore(sec_db))
    await seed_releases(sec_db, series_release())
    async with sec_db.begin() as db:
        await db.execute(update(Issue).values(store_date=date(2011, 2, 9)))
        await db.execute(
            update(WhatsNewReleaseCache).values(fetched_at=datetime.now(UTC) - timedelta(days=80))
        )
    reader.series.return_value = SeriesPage(
        items=(SeriesHit(id=99, title="Another"),), total=1, more=True
    )
    reply = (await post(authenticated_client, url, query="Existing", action="search")).json()
    assert [row["external_id"] for row in reply["results"]] == ["42", "99"]
    cached = reply["results"][0]
    assert cached["page_url"].endswith("/42/existing") and cached["issue_count"] is None
    choice = await reviewed(
        authenticated_client,
        url,
        query="Existing",
        external_id="42",
        release_revision=cached["release_revision"],
    )
    reader.catalog.assert_not_awaited()
    if changed:
        async with sec_db.begin() as db:
            await db.execute(update(WhatsNewReleaseCache).values(payload={"issues": []}))
    result = await post(authenticated_client, url, action="confirm", **choice)
    assert result.status_code == (409 if changed else 200), result.text
    reader.series.assert_awaited_once()
    if changed:
        reader.catalog.assert_not_awaited()


async def test_no_cached_suggestion_for_competing_series(target, authenticated_client, sec_db):
    reader, url, _ = target
    async with sec_db.begin() as db:
        await db.execute(update(Issue).values(store_date=date(2011, 2, 9)))
    other = series_release(locg_series_id=77)
    other["series"].update(
        locg_series_id=77, locg_url="https://leagueofcomicgeeks.com/comics/series/77/existing"
    )
    await seed_releases(sec_db, series_release(), other)
    reader.series.return_value = SeriesPage(items=(), total=0)
    response = await post(authenticated_client, url, action="search", query="Existing")
    assert response.json()["results"] == []


async def test_link_search_ignores_contradictory_cached_series_and_prefers_live(
    target, authenticated_client, sec_db, sec_app
):
    reader, url, _ = target
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=LocgStore(sec_db))
    async with sec_db.begin() as db:
        await db.execute(update(Issue).values(store_date=date(2011, 2, 9)))
    await seed_releases(sec_db, series_release(locg_series_id=77))
    reader.series.return_value = SeriesPage(items=(SeriesHit(id=55, title="Other"),), total=1)
    result = await post(authenticated_client, url, action="search", query="Existing")
    assert [r["external_id"] for r in result.json()["results"]] == ["55"]
    async with sec_db.begin() as db:
        await db.execute(
            update(WhatsNewReleaseCache).values(payload={"issues": [series_release()]})
        )
    reader.series.return_value = SeriesPage(items=(SeriesHit(id=42, title="Existing"),), total=1)
    sec_app.state.locg_discovery = LocgDiscovery(reader)
    rows = (await post(authenticated_client, url, action="search", query="Existing")).json()[
        "results"
    ]
    assert len(rows) == 1 and rows[0]["external_id"] == "42" and "release_revision" not in rows[0]


async def test_link_retains_locg_series_page_after_search_cache_expires(
    target, authenticated_client, sec_db, sec_app
):
    reader, series, _ = target
    reader.series.return_value = SeriesPage(
        items=(SeriesHit(id=42, title="Book", year=2010, slug="the-original-book"),), total=1
    )
    store = LocgStore(sec_db)
    await store.save_search("Book", reader.series.return_value)
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=store)
    choice = await search(authenticated_client, series)
    assert (await post(authenticated_client, series, action="confirm", **choice)).status_code == 200
    reader.series.assert_not_awaited()
    reader.reset_mock()
    sec_app.state.locg_discovery = LocgDiscovery(reader)
    expected = "https://leagueofcomicgeeks.com/comics/series/42/the-original-book"
    async with sec_db() as db:
        assert await db.scalar(select(SeriesExternalIdentity.resource_url)) == expected
    panel = (await authenticated_client.get(series)).json()
    assert panel["identities"][0]["page_url"] == expected
    assert not reader.mock_calls


async def test_older_locg_series_page_requires_a_matching_verified_issue_url(
    target, authenticated_client, sec_db
):
    reader, series, issue = target
    reader.series.return_value = SeriesPage(
        items=(SeriesHit(id=42, title="Devil's Reign: Omega", year=2022),), total=1
    )
    choice = await search(authenticated_client, series)
    assert (await post(authenticated_client, series, action="confirm", **choice)).status_code == 200
    reader.reset_mock()

    async def page():
        return (await authenticated_client.get(series)).json()["identities"][0].get("page_url")

    assert await page() is None
    async with sec_db.begin() as db:
        iid = int(issue.split("/")[4])
        (await db.get(Issue, iid)).issue_number_text = "1"
        db.add(
            IssueExternalIdentity(
                issue_id=iid,
                identity_namespace="locg",
                external_id="74",
                verification_state="verified",
                evidence_kind="user_selection",
                resource_url="https://leagueofcomicgeeks.com/comic/74/devils-reign-omega-1",
            )
        )
    assert await page() == "https://leagueofcomicgeeks.com/comics/series/42/devils-reign-omega"
    async with sec_db.begin() as db:
        await db.execute(update(IssueExternalIdentity).values(verification_state="stale"))
    assert await page() is None
    assert not reader.mock_calls


async def test_series_card_uses_only_matching_cached_locg_series_page(
    paused, target, authenticated_client, sec_db
):
    reader, series, _ = target
    page = "https://leagueofcomicgeeks.com/comics/series/42/book"
    await seed_releases(
        sec_db,
        release(series={"locg_series_id": 42, "locg_url": page}),
        release(series={"locg_series_id": 42, "locg_url": page.replace("/42/", "/43/")}),
        release(series={"locg_series_id": 43, "locg_url": page + "-other"}),
        release(series={"locg_series_id": 42, "locg_url": page + "?token=private"}),
    )
    panel = (await authenticated_client.get(series)).json()
    locg = next(i for i in panel["identities"] if i["namespace"] == "locg")
    assert locg.get("page_url") == page
    assert not reader.mock_calls


@pytest.mark.parametrize("upcoming", [False, True])
async def test_cached_release_link_requires_review_without_live_access(
    paused, authenticated_client, sec_db, upcoming
):
    reader, issue, store = paused
    client = authenticated_client
    variant = release(
        locg_issue_id=75,
        locg_url=release()["locg_url"] + "?variant=75",
        title="Book #1A Cover B Variant",
        price="9.99",
    )
    await seed_releases(sec_db, variant, release(), upcoming=upcoming)
    before = await store.diagnostics()
    response = await post(client, issue, action="candidates", parent_id="42")
    assert response.status_code == 200, response.text
    assert response.json()["next_page"] is None
    (row,) = response.json()["results"]
    assert row["external_id"] == "74" and row["title"] == "Book #1A"
    assert row["page_url"] == release()["locg_url"]
    assert row["store_date"] == "2011-02-09" and row["price"] == "3.99 USD"
    choice = dict(parent_id="42", external_id="74", release_revision=row["release_revision"])
    assert (
        await post(client, issue, action="preview", **{**choice, "external_id": "73"})
    ).status_code == 409
    assert (
        await post(client, issue, action="preview", **{**choice, "parent_id": "43"})
    ).status_code == 409
    checked = await reviewed(client, issue, **choice)
    async with sec_db() as session:
        assert await session.scalar(select(IssueExternalIdentity)) is None
    assert (await post(client, issue, action="confirm", **checked)).status_code == 200
    async with sec_db() as session:
        link = (await session.scalars(select(IssueExternalIdentity))).one()
        assert link.verification_state == "verified" and link.external_id == "74"
        assert link.resource_url == release()["locg_url"]
        local = await session.get(Issue, link.issue_id)
        assert local.title == "My title" and local.store_date is None
        assert (await session.scalars(select(IssueIdentityEvent))).one()
    after = await store.diagnostics()
    assert (before.hold, before.total) == (after.hold, after.total)
    assert not reader.mock_calls


@pytest.mark.parametrize("change", ["expired", "slug", "conflict", "owner"])
async def test_recheck_cached_release_on_confirm(paused, authenticated_client, sec_db, change):
    reader, issue, _ = paused
    client = authenticated_client
    await seed_releases(sec_db, release())
    found = await post(client, issue, action="candidates", parent_id="42")
    (row,) = found.json()["results"]
    checked = await reviewed(
        client, issue, parent_id="42", external_id="74", release_revision=row["release_revision"]
    )
    async with sec_db.begin() as db:
        if change == "expired":
            await db.execute(
                update(WhatsNewReleaseCache).values(
                    fetched_at=datetime.now(UTC) - timedelta(hours=7)
                )
            )
        elif change == "owner":
            sid = await db.scalar(select(Series.id).where(Series.title == "Existing"))
            other = Issue(
                series_id=sid, issue_number=2, issue_number_text="2", status=IssueStatus.OWNED
            )
            db.add(other)
            await db.flush()
            db.add(
                IssueExternalIdentity(
                    issue_id=other.id,
                    identity_namespace="locg",
                    external_id="74",
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
        elif change == "slug":
            item = release(locg_url="https://leagueofcomicgeeks.com/comic/74/changed")
            await db.execute(update(WhatsNewReleaseCache).values(payload={"issues": [item]}))
        else:
            await seed_releases(
                sec_db,
                release(
                    locg_issue_id=75, locg_url="https://leagueofcomicgeeks.com/comic/75/book-1a"
                ),
                upcoming=True,
            )
    assert (await post(client, issue, action="confirm", **checked)).status_code == 409
    assert await available(client, issue)
    assert not reader.mock_calls


@pytest.mark.parametrize(
    "bad",
    [
        {"locg_series_id": 43},
        {"issue_number": "1"},
        {"title": "Book Annual #1A"},
        {"title": "Another Book #1A"},
        {"title": "Book #1A Second Printing"},
        {"is_variant": True},
        {"locg_url": "https://leagueofcomicgeeks.com/comic/70/book-1a?variant=74"},
        {"locg_url": "https://example.com/comic/74/book-1a"},
        {"locg_issue_id": 75},
    ],
)
async def test_held_link_rejects_non_base_or_mismatched_release(
    paused, authenticated_client, sec_db, bad
):
    reader, issue, _ = paused
    await seed_releases(sec_db, release(**bad))
    response = await post(authenticated_client, issue, action="candidates", parent_id="42")
    assert response.status_code == 409
    assert "paused" in response.json()["detail"]
    assert not reader.mock_calls


async def test_link_rejects_disagreement_with_existing_ids(paused, authenticated_client, sec_db):
    reader, issue, _ = paused
    async with sec_db.begin() as db:
        local = await db.scalar(select(Issue).where(Issue.title == "My title"))
        db.add(
            IssueExternalIdentity(
                issue_id=local.id,
                identity_namespace="metron",
                external_id="88",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
    await seed_releases(sec_db, release(metron_issue_id=87))
    response = await post(authenticated_client, issue, action="candidates", parent_id="42")
    assert response.status_code == 409
    assert not reader.mock_calls


async def test_cached_catalog_precedes_feed_and_invalidates_old_review(
    paused, authenticated_client, sec_db
):
    reader, issue, store = paused
    client = authenticated_client
    await seed_releases(sec_db, release())
    response = await post(client, issue, action="candidates", parent_id="42")
    (row,) = response.json()["results"]
    checked = await reviewed(
        client, issue, parent_id="42", external_id="74", release_revision=row["release_revision"]
    )
    await store.save_page(
        CatalogPage(
            series_id=42,
            offset=0,
            total=1,
            items=(Publication(id=98, title="Book #1A", slug="book-1a"),),
        ),
        "generation-one",
    )
    assert (await post(client, issue, action="confirm", **checked)).status_code == 409
    catalog = await post(client, issue, action="candidates", parent_id="42")
    (hit,) = catalog.json()["results"]
    assert hit["external_id"] == "98" and "release_revision" not in hit
    assert await available(client, issue)
    assert not reader.mock_calls


async def test_disabled_provider_is_not_offered_for_new_links(target, authenticated_client):
    reader, series, _ = target
    client = authenticated_client
    assert await available(client, series)
    result = await client.put(
        "/api/v1/config/locg-access", json={"enabled": False}, headers=csrf(client)
    )
    assert result.status_code == 200
    assert not await available(client, series)
    assert (await post(client, series, action="search", query="Book")).status_code == 404
    reader.series.assert_not_awaited()


async def test_background_locg_confirm_keeps_catalog_io_out_of_the_request(
    target, authenticated_client, sec_app, sec_db, monkeypatch
):
    from unittest.mock import Mock

    from pullbox.services import series_provider_sync as sync

    reader, series, _ = target
    client = authenticated_client
    sid = int(series.split("/")[-2])
    async with sec_db.begin() as db:
        await db.execute(update(Issue).values(store_date=date(2010, 1, 1)))
    choice = await search(client, series)
    queue = Mock()
    monkeypatch.setattr(sec_app.state, "series_sync", queue, raising=False)
    result = await client.post(
        series + "/locg/confirm",
        json=choice,
        headers={**csrf(client), "X-Pullbox-Series-Sync": "background"},
    )
    assert result.status_code == 200, result.text
    reader.catalog.assert_not_awaited()
    assert result.json()["sync_queued"] is True
    queue.changed.set.assert_called_once()
    async with sec_db() as db:
        assert (await sync._row(db, sid)).payload["scope"] == ["locg"]


async def test_review_both_links_without_enrichment(target, authenticated_client, sec_db):
    reader, series, issue = target
    client = authenticated_client
    assert await available(client, series)
    assert not await available(client, issue)
    assert (await post(client, issue, action="candidates", parent_id="42")).status_code == 409
    reader.catalog.assert_not_awaited()
    choice = await search(client, series)
    assert not await available(client, issue)
    assert (await post(client, series, action="confirm", **choice)).status_code == 200
    assert not await available(client, series)
    assert await available(client, issue)
    sources = await client.get(series.replace("metadata-links", "metadata-editor/sources"))
    saved = next(row for row in sources.json()["sources"] if row["source"] == "locg")
    assert saved["values"] == {"title": "Book", "year_start": "2010"}
    reader.series.assert_awaited_once()
    assert (await post(client, issue, action="candidates", parent_id="43")).status_code == 409
    first = await post(client, issue, action="candidates", parent_id="42", page=1)
    assert first.json() == {"next_page": 2, "results": []}
    assert (
        await post(client, issue, action="preview", parent_id="42", external_id="72")
    ).status_code == 409
    last = await post(client, issue, action="candidates", parent_id="42", page=2)
    assert [r["external_id"] for r in last.json()["results"]] == ["74"]
    cached = await post(client, issue, action="candidates", parent_id="42")
    assert cached.json() == last.json()
    for wrong in ("72", "73", "777"):
        assert (
            await post(client, issue, action="preview", external_id=wrong, parent_id="42")
        ).status_code == 409
    checked = await reviewed(client, issue, parent_id="42", external_id="74")
    async with sec_db() as session:
        assert await session.scalar(select(IssueExternalIdentity)) is None
    assert (await post(client, issue, action="confirm", **checked)).status_code == 200
    assert not await available(client, issue)
    async with sec_db() as session:
        link = (await session.scalars(select(IssueExternalIdentity))).one()
        assert (link.identity_namespace, link.external_id, link.verification_state) == (
            "locg",
            "74",
            "verified",
        )
        assert link.resource_url == "https://leagueofcomicgeeks.com/comic/74/book-1a"
        event = (await session.scalars(select(IssueIdentityEvent))).one()
        assert json.loads(event.request_json)["actor_user_id"]
        local = await session.get(Issue, link.issue_id)
        assert (local.title, local.status) == ("My title", IssueStatus.OWNED)
        assert (await session.get(Series, local.series_id)).title == "Existing"
    reader.series.assert_awaited_once_with("Book")
    reader.publications.assert_not_awaited()
    assert reader.catalog.await_args_list == [call(42, 0), call(42, 2)]


async def test_stale_preview_disabled_and_csrf(target, authenticated_client, sec_app, sec_db):
    reader, series, _issue = target
    client = authenticated_client
    assert (await client.post(series + "/locg/search", json={"query": "Book"})).status_code == 403
    assert (
        await post(client, series, action="preview", external_id="42", query="Book")
    ).status_code == 409
    choice = await search(client, series)
    async with sec_db.begin() as session:
        (await session.scalar(select(Series).where(Series.title == "Existing"))).title = "Changed"
    assert (await post(client, series, action="confirm", **choice)).status_code == 409
    refreshed = await reviewed(client, series, external_id="42", query="Book")
    sec_app.state.locg_discovery = LocgDiscovery(reader)
    assert (await post(client, series, action="confirm", **refreshed)).status_code == 409
    sec_app.state.locg_discovery = None
    assert not await available(client, series)
    assert (await post(client, series, action="search", query="Book")).status_code == 404
    async with sec_db() as session:
        assert await session.scalar(select(SeriesExternalIdentity)) is None
    reader.series.assert_awaited_once_with("Book")


async def test_recheck_owner_and_parent_before_saving(target, authenticated_client, sec_db):
    _reader, series, issue = target
    client = authenticated_client
    choice = await search(client, series)
    async with sec_db.begin() as session:
        other = Series(title="Other", sort_title="other")
        session.add(other)
        await session.flush()
        session.add(
            SeriesExternalIdentity(
                series_id=other.id,
                identity_namespace="locg",
                external_id="42",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
    assert (await post(client, series, action="confirm", **choice)).status_code == 409
    async with sec_db.begin() as session:
        owner = await session.scalar(select(SeriesExternalIdentity))
        assert owner.series_id != int(series.split("/")[-2])
        await session.delete(owner)
    assert (await post(client, series, action="confirm", **choice)).status_code == 200
    for page in (1, 2):
        assert (
            await post(client, issue, action="candidates", parent_id="42", page=page)
        ).status_code == 200
    checked = await reviewed(client, issue, external_id="74", parent_id="42")
    async with sec_db.begin() as session:
        link = await session.scalar(select(SeriesExternalIdentity))
        link.revision += 1
    assert (await post(client, issue, action="confirm", **checked)).status_code == 409
    async with sec_db() as session:
        assert await session.scalar(select(IssueExternalIdentity)) is None


@pytest.mark.parametrize(
    "kind",
    [
        SeriesType.HARDCOVER,
        SeriesType.TPB,
        SeriesType.OMNIBUS,
        SeriesType.COMPENDIUM,
        SeriesType.DELUXE,
        SeriesType.ANNUAL,
        SeriesType.GRAPHIC_NOVEL,
        SeriesType.VOLUME,
        SeriesType.SPECIAL,
        SeriesType.ONE_SHOT,
    ],
)
async def test_standalone_links_one_publication_not_parent(
    target, authenticated_client, sec_db, kind
):
    reader, series, issue = target
    client = authenticated_client
    async with sec_db.begin() as db:
        await db.execute(update(Series).values(series_type=kind, issue_count=1))
        await db.execute(update(Issue).values(issue_number_text="1"))
    reader.publications.return_value = PublicationPage(
        series_id=42,
        total=3,
        items=(
            Publication(id=74, title="Book Omnibus HC", slug="book-omnibus-hc", year=2010),
            Publication(id=75, title="Book Omnibus HC", variant_of=74),
            Publication(id=76, title="Book Vol. 2 TPB", slug="book-vol-2-tpb", year=2011),
        ),
    )
    assert await available(client, series)
    assert (await client.get(issue)).json()["can_link_locg_edition"]
    response = await post(client, series, action="search", query="Book")
    assert response.status_code == 200, response.text
    rows = response.json()["results"]
    assert not response.json()["count_ticket"]
    assert [r["external_id"] for r in rows if r.get("edition_parent_id")] == ["74", "76"]
    assert (
        await post(
            client, series, action="preview", query="Book", external_id="75", edition_parent_id="42"
        )
    ).status_code == 409
    if kind == SeriesType.OMNIBUS:
        assert (
            await post(client, series, action="preview", query="Book", external_id="42")
        ).status_code == 409
    choice = await reviewed(client, series, query="Book", external_id="74", edition_parent_id="42")
    response = await post(client, series, action="confirm", **choice)
    assert response.status_code == 200, response.text
    assert not await available(client, series)
    for url in (issue, series):
        data = (await client.get(url)).json()
        identity = data["identities"][0]
        if url == series:
            assert identity["external_id"] == "42"
            assert identity["edition_external_id"] == "74"
            assert "page_url" not in identity
        else:
            assert identity["external_id"] == "74"
            assert identity["page_url"].endswith("/comic/74/book-omnibus-hc")
        if url == issue:
            assert data["can_refresh"]
            assert not data.get("can_link_locg_edition")
    async with sec_db() as db:
        assert await db.scalar(select(SeriesExternalIdentity)) is None
        assert (await db.scalar(select(IssueExternalIdentity))).external_id == "74"
    reader.catalog.assert_not_awaited()
    reader.issue_details.assert_not_awaited()


async def test_edition_refresh_editor_enrichment_and_unlink(
    target, authenticated_client, sec_db, sec_app
):
    from pullbox.models import CreatorCredit, IssueVariant
    from pullbox.providers.metadata.locg import IssueDetails
    from pullbox.services import (
        character_registry,
        creator_profiles,
        locg_enrichment,
        locg_refresh,
        series_provider_sync,
    )
    from pullbox.services.metadata_series_refresh import refresh_series_catalog_from_sources
    from pullbox.services.metadata_series_refresh_state import read_series_refresh_state
    from pullbox.services.variant_artwork import variants
    from tests.api.test_issue_unlink import unlink

    reader, series, issue = target
    sid, iid = int(series.split("/")[-2]), int(issue.split("/")[-2])
    client = authenticated_client
    async with sec_db.begin() as db:
        await db.execute(update(Series).values(series_type=SeriesType.OMNIBUS, issue_count=1))
        await db.execute(update(Issue).values(issue_number_text="1"))
    reader.publications.return_value = PublicationPage(
        series_id=42,
        total=1,
        items=(Publication(id=74, title="Book Omnibus HC", slug="book-omnibus-hc", year=2010),),
    )
    reader.issue_details.return_value = IssueDetails.model_validate(
        {
            "description": "The selected book.",
            "parent_slug": "book-parent",
            "page_count": 320,
            "alternate_covers": [
                {"external_id": "76", "name": "Book 2nd Printing", "category": "reprint"}
            ],
            "contents": [
                dict(
                    external_id=str(i),
                    sequence_number=i,
                    content_kind=kind,
                    content_type=kind,
                    title_inferred=False,
                    page_count_uncertain=False,
                    appearances=[
                        dict(
                            kind="characters",
                            external_id=str(i),
                            resource_external_id=str(i),
                            name=name,
                        )
                    ],
                    credits=[
                        dict(
                            role="Writer",
                            literal_text=f"Writer {i}",
                            linked_person_id=str(i),
                            credit_scope="story",
                        )
                    ],
                )
                for i, (kind, name) in enumerate([("story", "Hero"), ("preview", "Guest")], 1)
            ],
        }
    )
    discovery = LocgDiscovery(reader, store=LocgStore(sec_db))
    sec_app.state.locg_discovery = discovery
    await post(client, series, action="search", query="Book")
    args = dict(query="Book", external_id="74", edition_parent_id="42")
    choice = await reviewed(client, series, **args)
    assert (await post(client, series, action="confirm", **choice)).status_code == 200
    async with sec_db() as db:
        state = await read_series_refresh_state(db, sid)
        editor = await locg_refresh.prepare_issue(db, discovery, state)
        assert editor and editor.external_id == "74" and editor.parent_id == "42"
        await db.rollback()
        row = await editor.compare(state, remote=True)
        assert row.values["page_count"] == "320"
        assert reader.issue_details.await_args.args[1].title == "Book Omnibus HC"
        assert reader.issue_details.await_args.args[1].slug == "book-omnibus-hc"
        await editor.remember(db)
        await db.commit()
        assert [p.name for p in await character_registry.cast(db, iid)] == ["Hero"]
        (alternate,) = await variants(db, iid)
        assert alternate.variant_id == await db.scalar(
            select(IssueVariant.id).where(IssueVariant.issue_id == iid, IssueVariant.is_reprint)
        )
        assert alternate.variant_id is not None
        credits = creator_profiles.verified_credits().where(
            Issue.id == iid, CreatorCredit.scope == "story"
        )
        assert [c.credited_as for c in await db.scalars(credits)] == ["Writer 1"]
        assert {
            p.name for p in await character_registry.cast(db, iid, include_supplemental=True)
        } == {"Hero", "Guest"}
        assert not await db.scalar(select(SeriesExternalIdentity))
        async with db.begin_nested() as change:
            await db.execute(
                update(IssueExternalIdentity).values(revision=IssueExternalIdentity.revision + 1)
            )
            assert not await character_registry.cast(db, iid)
            assert not await db.scalar(credits)
            await change.rollback()
        async with db.begin_nested() as change:
            db.add(Issue(series_id=sid, issue_number=2, issue_number_text="2"))
            await db.flush()
            assert not await variants(db, iid)
            assert not await character_registry.cast(db, iid)
            assert not await db.scalar(credits)
            await change.rollback()
        assert (await locg_enrichment.read_cached(db, state, {iid: frozenset(["description"])}))[
            iid
        ]["description"][1] == "The selected book."
        assert "locg" in await series_provider_sync.verified_parents(db, sid)
        await db.rollback()
        from pullbox.providers.metadata.locg import SeriesOverview

        reader.series_details.return_value = SeriesHit(
            id=42,
            title="Original ongoing series",
            publisher="Other publisher",
            slug="book-parent",
            year=1980,
            issue_count=90,
            overview=SeriesOverview(
                description="Series synopsis.",
                year_end=1990,
                genres="Mystery",
                keywords="Pixel Age",
                language="en",
                archive_format="Limited Series",
            ),
        )
        await refresh_series_catalog_from_sources(db, sid, locg=discovery)
        await db.commit()
        refreshed = await read_series_refresh_state(db, sid)
        assert len(refreshed.issues) == 1
        assert refreshed.series.values.title == "Existing"
        assert refreshed.series.values.year_start == 2010
        assert refreshed.series.values.year_end is None
        assert refreshed.series.values.genres == ("Mystery",)
        assert refreshed.series.values.keywords == ("Pixel Age",)
        assert refreshed.series.values.language == "en"
        assert refreshed.series.values.archive_format != "Limited Series"
        assert not await db.scalar(select(SeriesExternalIdentity))
        cached = await locg_enrichment.read_cached(
            db, refreshed, {0: frozenset({"genres", "year_end"})}
        )
        assert set(cached[0]) == {"genres"}
    identity = (await client.get(series)).json()["identities"][0]
    assert identity["page_url"].endswith("/comics/series/42/book-parent")
    url = f"/api/v1/series/{sid}/metadata-editor/sources"
    for result in (await client.get(url), await client.post(url, json={}, headers=csrf(client))):
        provider = next(row for row in result.json()["sources"] if row["source"] == "locg")
        assert provider["values"]["title"] == "Book Omnibus HC"
        assert provider["values"]["description"] == "Series synopsis."
        assert provider["values"]["genres"] == "Mystery"
        assert provider["proofs"]["genres"]
        assert "year_end" not in provider["values"]
        assert "archive_format" not in provider["values"]
    reader.series_details.assert_awaited_once_with(42, "book-parent")
    reader.catalog.assert_not_awaited()
    reader.issue_details.assert_awaited_once()
    preview = await unlink(client, iid, namespace="locg", external_id="74")
    assert preview.status_code == 200, preview.text
    confirmed = await unlink(
        client, iid, preview.json()["review_key"], namespace="locg", external_id="74"
    )
    assert confirmed.status_code == 200, confirmed.text
    async with sec_db() as db:
        from pullbox.models import LocgEditionParent

        assert not await db.scalar(select(LocgEditionParent))
        assert not await character_registry.cast(db, iid)
        assert not await db.scalar(credits)
        assert not await db.scalar(select(IssueVariant.id).where(IssueVariant.is_reprint))
    assert await available(client, series)
    assert (await post(client, series, action="confirm", **choice)).status_code == 409
    again = await reviewed(client, series, **args)
    assert (await post(client, series, action="confirm", **again)).status_code == 200


@pytest.mark.parametrize("multiple", [False, True])
async def test_edition_without_format_needs_a_complete_singleton_catalog(
    target, authenticated_client, sec_db, multiple
):
    reader, series, _ = target
    client = authenticated_client
    async with sec_db.begin() as db:
        await db.execute(update(Series).values(series_type=SeriesType.HARDCOVER, issue_count=1))
        await db.execute(update(Issue).values(issue_number_text="1"))
    reader.publications.return_value = PublicationPage(series_id=42, total=0, items=())
    reader.catalog.side_effect = [
        CatalogPage(
            series_id=42,
            offset=0,
            total=2,
            items=(
                Publication(id=74, title="Book", slug="book"),
                Publication(id=75, title="Book #2", variant_of=None if multiple else 74),
            ),
        )
    ]
    rows = (await post(client, series, action="search", query="Book")).json()["results"]
    assert rows[0]["check_single"]
    reader.catalog.assert_not_awaited()
    result = await post(
        client, series, action="search", query="Book", selected="42", check_single=True
    )
    if multiple:
        assert result.status_code == 409
        return
    assert result.status_code == 200, result.text
    assert [x["external_id"] for x in result.json()["results"]] == ["74"]
    choice = await reviewed(client, series, query="Book", external_id="74", edition_parent_id="42")
    assert (await post(client, series, action="confirm", **choice)).status_code == 200
    assert not await available(client, series)
    reader.catalog.assert_awaited_once()


async def test_old_edition_after_expired_search_recovers_only_exact_publication(
    target, authenticated_client, sec_db, sec_app
):
    from sqlalchemy import delete

    from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
    from pullbox.providers.metadata.locg import IssueDetails
    from pullbox.services import locg_refresh
    from pullbox.services.metadata_series_refresh_state import read_series_refresh_state

    reader, series, _ = target
    sid = int(series.split("/")[-2])
    client = authenticated_client
    async with sec_db.begin() as db:
        await db.execute(
            update(Series).values(
                series_type=SeriesType.OMNIBUS, issue_count=1, metadata_source="locg"
            )
        )
        await db.execute(update(Issue).values(issue_number_text="1"))
    reader.publications.return_value = PublicationPage(
        series_id=42,
        total=2,
        items=(
            Publication(id=75, title="Sibling Omnibus HC", slug="sibling-hc"),
            Publication(id=74, title="Book Omnibus HC", slug="book-omnibus-hc"),
        ),
    )
    reader.issue_details.return_value = IssueDetails(page_count=300, parent_slug="book")
    await post(client, series, action="search", query="Book")
    choice = await reviewed(client, series, query="Book", external_id="74", edition_parent_id="42")
    assert (await post(client, series, action="confirm", **choice)).status_code == 200
    async with sec_db.begin() as db:
        event = await db.scalar(select(IssueIdentityEvent))
        await db.execute(
            update(IssueExternalIdentity).values(
                evidence_locator=event.request_json, resource_url=None
            )
        )
    reader.reset_mock()
    discovery = LocgDiscovery(reader, store=LocgStore(sec_db))
    async with sec_db() as db:
        state = await read_series_refresh_state(db, sid)
        editor = await locg_refresh.prepare_issue(db, discovery, state)
        assert editor
        await db.rollback()
        await editor.compare(state, remote=False)
        reader.publications.assert_not_awaited()
        detail, notice = await locg_refresh.issue_details(editor, state)
        assert detail and not notice
        reader.publications.assert_awaited_once_with("", 42)
        assert reader.issue_details.await_args.args[1].id == 74
        await editor.remember(db)
        await db.execute(delete(Entry).where(Entry.cache_kind == "locg-search-v1"))
        await db.commit()
    links = (await client.get(series)).json()
    identity = links["identities"][0]
    assert identity["external_id"] == "42"
    assert identity["page_url"].endswith("/comics/series/42/book")
    assert identity["edition_external_id"] == "74"
    assert identity["edition_page_url"].endswith("/comic/74/book-omnibus-hc")
    reader.catalog.assert_not_awaited()


async def test_standalone_cannot_claim_parent_series(target, authenticated_client, sec_db):
    reader, series, _issue = target
    async with sec_db.begin() as session:
        (
            await session.scalar(select(Series).where(Series.title == "Existing"))
        ).series_type = SeriesType.OMNIBUS
    assert await available(authenticated_client, series)
    assert (
        await post(authenticated_client, series, action="preview", query="Book", external_id="42")
    ).status_code == 409
    reader.series.assert_not_awaited()


@pytest.mark.parametrize("case", ["match", "different_day", "duplicate", "tpb", "refresh"])
async def test_collected_volumes_share_parent_but_keep_book_identity(
    target, authenticated_client, sec_db, sec_app, case
):
    from pullbox.models.series import IssueCatalogState
    from pullbox.providers.metadata.locg import EditionDetail, IssueDetails
    from pullbox.schemas.series_metadata_links import SeriesSyncStatus
    from pullbox.services import (
        locg_catalog_refresh,
        locg_enrichment,
        locg_refresh,
        series_sync_notices,
    )
    from pullbox.services.metadata_series_refresh import refresh_series_catalog_from_sources
    from pullbox.services.metadata_series_refresh_state import read_series_refresh_state

    reader, series, _ = target
    client = authenticated_client
    sid = int(series.split("/")[-2])
    discovery = sec_app.state.locg_discovery
    tpb = case == "tpb"
    kind = IssueType.TPB if tpb else IssueType.GN
    fmt = "TP" if tpb else "GN TP"
    first, second = date(2017, 7, 5), date(2020, 3, 18)
    async with sec_db.begin() as db:
        await db.execute(
            update(Series).values(
                title="Book",
                issue_count=2,
                issue_catalog_state=IssueCatalogState.COMPLETE,
                series_type=SeriesType.TPB if tpb else SeriesType.GRAPHIC_NOVEL,
            )
        )
        await db.execute(
            update(Issue).values(issue_number_text="1", issue_type=kind, store_date=first)
        )
        book = Issue(
            series_id=sid, issue_number=2, issue_number_text="2", issue_type=kind, store_date=second
        )
        db.add(book)
        await db.flush()
        iid = book.id
    rows = (
        Publication(
            id=82,
            title=f"Book Vol. 2 {fmt}",
            slug="book-2",
            store_date=date(2020, 3, 19) if case == "different_day" else second,
        ),
        Publication(
            id=83,
            title=f"Book Vol. 2 {fmt}",
            slug="other",
            variant_of=None if case == "duplicate" else 82,
            store_date=second,
        ),
        Publication(id=81, title=f"Book Vol. 1 {fmt}", slug="book-1", store_date=first),
    )
    reader.catalog.side_effect = None
    reader.catalog.return_value = CatalogPage(series_id=42, offset=0, items=rows, lazy=True)
    if case == "refresh":
        async with sec_db.begin() as db:
            db.add(
                SeriesExternalIdentity(
                    series_id=sid,
                    identity_namespace="locg",
                    external_id="42",
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
        async with sec_db(autoflush=False) as db:
            await refresh_series_catalog_from_sources(db, sid, locg=discovery)
            await db.commit()
    else:
        choice = await search(client, series)
        result = await post(client, series, action="confirm", **choice)
        assert result.status_code == 200, result.text
        assert result.json()["issue_links"]["linked"] == (
            1 if case in ("different_day", "duplicate") else 2
        )
    reader.issue_details.assert_not_awaited()
    if case in ("different_day", "duplicate"):
        url = f"/api/v1/issues/{iid}/metadata-links"
        response = await post(client, url, action="candidates", parent_id="42")
        assert response.status_code == 200, response.text
        choices = response.json()["results"]
        assert {r["external_id"] for r in choices} == (
            {"82", "83"} if case == "duplicate" else {"82"}
        )
        wrong = await post(client, url, action="preview", parent_id="42", external_id="81")
        assert wrong.status_code == 409
        preview = await reviewed(client, url, parent_id="42", external_id="82")
        assert (await post(client, url, action="confirm", **preview)).status_code == 200
    async with sec_db() as db:
        state = await read_series_refresh_state(db, sid)
        assert len(state.issues) == 2
        progress = SeriesSyncStatus(
            run_id="0" * 32, phase="finished", notices=[locg_catalog_refresh.NEEDS_STANDALONE_ISSUE]
        )
        await series_sync_notices.reconcile_notices(db, sid, {"locg": "42"}, progress, [])
        assert not progress.notices
        linked = dict(
            (
                await db.execute(
                    select(Issue.issue_number_text, IssueExternalIdentity.external_id).join(
                        IssueExternalIdentity, IssueExternalIdentity.issue_id == Issue.id
                    )
                )
            ).all()
        )
        assert linked == {"1": "81", "2": "82"}
        catalog, notice = await locg_catalog_refresh.read_catalog(discovery, state)
        assert catalog and not notice, notice
        assert {r.text: r.id for r in catalog.selection.issues} == {"1": 81, "2": 82}
        subset = await read_series_refresh_state(db, sid, issue_ids=(iid,))
        editor = await locg_refresh.prepare_issue(db, discovery, subset)
        assert editor and isinstance(editor.linked, EditionDetail)
        assert editor.linked.title == rows[0].title and editor.linked.local_number == "2"
        reader.issue_details.return_value = IssueDetails(description="Second volume")
        result, notice = await locg_refresh.issue_details(editor, subset)
        assert result and not notice and result.values["description"] == "Second volume"
        reader.issue_details.assert_awaited_once_with(42, editor.linked)
        assert (await db.get(Issue, iid)).store_date == second
    store = LocgStore(sec_db)
    await store.save_detail(
        42, editor.linked, reader.issue_details.return_value, datetime.now(UTC), editor.binding
    )
    async with sec_db() as db:
        values = await locg_enrichment.read_cached(
            db, state, {m.local_id: frozenset({"description"}) for m in state.issues}
        )
        assert set(values) == {iid} and values[iid]["description"][1] == "Second volume"


@pytest.mark.parametrize(
    "case", ["refresh", "link", "background", "disputed", "duplicate", "typed"]
)
async def test_expand_book_catalog_from_verified_first_book(
    target, authenticated_client, sec_db, sec_app, case, monkeypatch
):
    from pullbox.models.series import IssueCatalogState
    from pullbox.providers.metadata.locg import EditionDetail
    from pullbox.services import locg_refresh
    from pullbox.services.metadata_series_refresh import (
        SeriesRefreshError,
        refresh_series_catalog_from_sources,
    )
    from pullbox.services.metadata_series_refresh_state import read_series_refresh_state

    reader, series, issue = target
    sid, iid = (int(url.split("/")[-2]) for url in (series, issue))
    discovery = sec_app.state.locg_discovery
    days = (date(2024, 1, 3), date(2024, 11, 5), date(2025, 4, 22))
    async with sec_db.begin() as db:
        await db.execute(
            update(Series).values(
                title="Book",
                monitored=False,
                issue_count=1,
                series_type=SeriesType.STANDARD,
                issue_catalog_state=IssueCatalogState.COMPLETE,
            )
        )
        await db.execute(
            update(Issue).values(
                issue_number_text="1",
                title="Book One",
                issue_type=IssueType.ISSUE,
                store_date=date(2024, 1, 4) if case == "disputed" else days[0],
            )
        )
        if case == "typed":
            await db.execute(update(Series).values(series_type=SeriesType.TPB, issue_count=2))
            await db.execute(update(Issue).values(issue_type=IssueType.TPB))
            db.add(
                Issue(
                    series_id=sid,
                    issue_number=2,
                    issue_number_text="2",
                    issue_type=IssueType.TPB,
                    store_date=days[1],
                    status=IssueStatus.SKIPPED,
                )
            )
        if case not in {"link", "background"}:
            db.add(
                SeriesExternalIdentity(
                    series_id=sid,
                    identity_namespace="locg",
                    external_id="42",
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
    rows = [
        Publication(
            id=81 + n, title=f"Book \u2013 Book {name} TP", slug=f"book-{n + 1}", store_date=days[n]
        )
        for n, name in enumerate(("One", "Two", "Three"))
    ]
    if case == "duplicate":
        rows.append(rows[1].model_copy(update={"id": 84, "slug": "second-printing"}))
    reader.catalog.side_effect = None
    reader.catalog.return_value = CatalogPage(
        series_id=42, offset=0, items=tuple(reversed(rows)), lazy=True
    )
    if case == "background":
        from pullbox.services import series_provider_sync as sync

        queue = sync.SeriesSyncQueue(sec_db, AsyncMock(), AsyncMock(), discovery)
        monkeypatch.setattr(sec_app.state, "series_sync", queue, raising=False)
        choice = await search(authenticated_client, series)
        response = await authenticated_client.post(
            series + "/locg/confirm",
            json=choice,
            headers={**csrf(authenticated_client), "X-Pullbox-Series-Sync": "background"},
        )
        assert response.status_code == 200, response.text
        reader.catalog.assert_not_awaited()
        await queue.step(sid)
        async with sec_db() as db:
            run = await sync.status(db, sid)
            assert run.phase == "issues" and run.total == 3 and not run.notices, run
            assert (await db.get(Series, sid)).issue_count == 3
            assert run.locg_linked_count == 1
        reader.catalog.assert_awaited_once()
    if case == "link":
        choice = await search(authenticated_client, series)
        response = await post(authenticated_client, series, action="confirm", **choice)
        assert response.status_code == 200, response.text
        assert response.json()["issue_links"]["linked"] == 1
    if case == "disputed":
        async with sec_db() as db:
            with pytest.raises(SeriesRefreshError, match="confirm a matching issue"):
                await refresh_series_catalog_from_sources(db, sid, locg=discovery)
            await db.rollback()
            assert (await db.get(Series, sid)).issue_count == 1
            assert not await db.scalar(select(IssueExternalIdentity))
        response = await post(authenticated_client, issue, action="candidates", parent_id="42")
        assert response.status_code == 200, response.text
        assert [r["external_id"] for r in response.json()["results"]] == ["81"]
        return
    expected = {"1": "81", "3": "83"}
    if case != "duplicate":
        expected["2"] = "82"
    for _ in range(2):
        async with sec_db(autoflush=False) as db:
            result = await refresh_series_catalog_from_sources(db, sid, locg=discovery)
            assert result.series.issue_count == len(expected), result.notices
            assert bool(result.notices) == (case == "duplicate")
            await db.commit()
    async with sec_db() as db:
        saved = (
            await db.execute(
                select(Issue, IssueExternalIdentity.external_id).join(
                    IssueExternalIdentity, Issue.id == IssueExternalIdentity.issue_id
                )
            )
        ).all()
        assert {book.issue_number_text: key for book, key in saved} == expected
        for book, key in saved:
            row = rows[int(key) - 81]
            assert book.store_date == row.store_date
            if book.id == iid:
                assert book.status is IssueStatus.OWNED and book.title == "Book One"
            else:
                assert book.status is IssueStatus.SKIPPED and book.issue_type is IssueType.TPB
            state = await read_series_refresh_state(db, sid, issue_ids=(book.id,))
            editor = await locg_refresh.prepare_issue(db, discovery, state)
            assert editor and isinstance(editor.linked, EditionDetail)
            assert editor.linked.title == row.title and editor.linked.slug == row.slug
    reader.issue_details.assert_not_awaited()


def joker_editions():
    return (
        Publication(
            id=4150415,
            title="The Joker: Death of the Family TP",
            slug="the-joker-death-of-the-family-tp",
            store_date=date(2014, 4, 16),
            year=2014,
        ),
        Publication(
            id=9202616,
            title="The Joker: Death of the Family HC",
            slug="the-joker-death-of-the-family-hc",
            store_date=date(2013, 10, 16),
            year=2013,
        ),
        Publication(id=77, title="The Joker: Death of the Family HC", variant_of=9202616),
    )


async def joker_volume(sec_db):
    async with sec_db.begin() as db:
        await db.execute(update(Series).values(series_type=SeriesType.VOLUME, issue_count=1))
        await db.execute(
            update(Issue).values(
                issue_type=IssueType.TPB, issue_number_text="1", store_date=date(2013, 10, 16)
            )
        )


async def test_volume_with_one_tpb_offers_editions_not_parent(target, authenticated_client, sec_db):
    reader, series, _ = target
    await joker_volume(sec_db)
    reader.publications.return_value = PublicationPage(
        series_id=42, items=joker_editions(), total=3
    )
    result = await post(authenticated_client, series, action="search", query="Book")
    assert result.status_code == 200, result.text
    assert {row["external_id"] for row in result.json()["results"]} == {"4150415", "9202616"}
    assert (
        await post(authenticated_client, series, action="preview", query="Book", external_id="42")
    ).status_code == 409


@pytest.fixture
async def linked_joker(target, authenticated_client, sec_db):
    reader, series, issue = target
    choice = await search(authenticated_client, series)
    assert (await post(authenticated_client, series, action="confirm", **choice)).status_code == 200
    await joker_volume(sec_db)
    reader.catalog.side_effect = None
    reader.catalog.return_value = CatalogPage(
        series_id=42, offset=0, items=joker_editions(), total=3
    )
    return reader, series, issue


@pytest.mark.parametrize("chosen", ["4150415", "9202616"])
async def test_link_exact_edition_under_verified_parent(
    linked_joker, authenticated_client, sec_db, sec_app, chosen
):
    from pullbox.providers.metadata.locg import EditionDetail
    from pullbox.services import locg_catalog_refresh, locg_refresh
    from pullbox.services.metadata_series_refresh_state import read_series_refresh_state

    reader, series, issue = linked_joker
    client = authenticated_client
    result = await post(client, issue, action="candidates", parent_id="42")
    assert result.status_code == 200, result.text
    rows = {row["external_id"]: row for row in result.json()["results"]}
    assert set(rows) == {"4150415", "9202616"}
    assert rows["4150415"]["format_label"] == "Trade paperback"
    assert rows["9202616"]["store_date"] == "2013-10-16"
    printing = next(row for row in joker_editions() if str(row.id) == chosen)
    assert rows[chosen]["page_url"].endswith(printing.slug)
    for invalid in ("77", "42", "123"):
        invalid_preview = await post(
            client, issue, action="preview", parent_id="42", external_id=invalid
        )
        assert invalid_preview.status_code == 409
    preview = await post(client, issue, action="preview", parent_id="42", external_id=chosen)
    assert preview.status_code == 200, preview.text
    assert preview.json()["current"]["format_label"] == "TPB"
    assert preview.json()["current"]["store_date"] == "2013-10-16"
    assert preview.json()["candidate"]["title"] == rows[chosen]["title"]
    async with sec_db() as db:
        assert await db.scalar(select(IssueExternalIdentity)) is None
    confirmed = await post(
        client,
        issue,
        action="confirm",
        parent_id="42",
        external_id=chosen,
        fingerprint=preview.json()["review"]["fingerprint"],
    )
    assert confirmed.status_code == 200, confirmed.text
    reader.catalog.assert_awaited_once_with(42, 0)
    reader.issue_details.assert_not_awaited()
    discovery = sec_app.state.locg_discovery
    async with sec_db() as db:
        assert (await db.scalar(select(SeriesExternalIdentity))).external_id == "42"
        assert (await db.scalar(select(IssueExternalIdentity))).external_id == chosen
        state = await read_series_refresh_state(db, int(series.split("/")[-2]))
        assert state.issues[0].values.store_date == date(2013, 10, 16)
        editor = await locg_refresh.prepare_issue(db, discovery, state)
        assert editor and isinstance(editor.linked, EditionDetail)
        assert str(editor.linked.id) == chosen and editor.linked.title == rows[chosen]["title"]
        await db.rollback()
        catalog, notice = await locg_catalog_refresh.read_catalog(discovery, state)
        assert not notice and catalog
        assert [str(i.id) for i in catalog.selection.issues] == [chosen]
        other = next(
            row for row in joker_editions() if not row.variant_of and str(row.id) != chosen
        )
        reader.catalog.return_value = CatalogPage(series_id=42, offset=0, items=(other,), total=1)
        catalog, notice = await locg_catalog_refresh.read_catalog(discovery, state)
        assert not catalog and notice


async def test_edition_only_catalog_does_not_link_a_regular_issue(
    linked_joker, authenticated_client, sec_db
):
    _, _, issue = linked_joker
    async with sec_db.begin() as db:
        await db.execute(update(Series).values(series_type=SeriesType.STANDARD))
        await db.execute(update(Issue).values(issue_type=IssueType.ISSUE))
    response = await post(authenticated_client, issue, action="candidates", parent_id="42")
    assert response.status_code == 409 and "Check the series link" in response.text
    response = await post(
        authenticated_client, issue, action="preview", parent_id="42", external_id="4150415"
    )
    assert response.status_code == 409


async def test_linked_editions_require_complete_catalog_without_numbered_issues(
    linked_joker, authenticated_client
):
    reader, _, issue = linked_joker
    reader.catalog.side_effect = [
        CatalogPage(series_id=42, offset=0, items=joker_editions(), total=4, more=True),
        CatalogPage(series_id=42, offset=3, items=(Publication(id=81, title="Book #1"),), total=4),
    ]
    first = await post(authenticated_client, issue, action="candidates", parent_id="42")
    assert first.json() == {"next_page": 2, "results": []}
    args = dict(action="preview", parent_id="42", external_id="4150415")
    assert (await post(authenticated_client, issue, **args)).status_code == 409
    second = await post(authenticated_client, issue, action="candidates", parent_id="42", page=2)
    assert [row["external_id"] for row in second.json()["results"]] == ["81"]
    assert (await post(authenticated_client, issue, **args)).status_code == 409


@pytest.mark.parametrize("change", ["parent", "sibling", "catalog", "date"])
async def test_linked_edition_rechecks_preview(
    linked_joker, authenticated_client, sec_db, sec_app, change
):
    _, series, issue = linked_joker
    client = authenticated_client
    assert (await post(client, issue, action="candidates", parent_id="42")).status_code == 200
    choice = await reviewed(client, issue, parent_id="42", external_id="4150415")
    async with sec_db.begin() as db:
        if change == "parent":
            await db.execute(update(SeriesExternalIdentity).values(revision=2))
        elif change == "sibling":
            db.add(
                Issue(series_id=int(series.split("/")[-2]), issue_number=2, issue_number_text="2")
            )
        elif change == "date":
            await db.execute(update(Issue).values(store_date=date(2014, 4, 16)))
        else:
            sec_app.state.locg_discovery.clear_responses()
    assert (await post(client, issue, action="confirm", **choice)).status_code == 409
    async with sec_db() as db:
        assert await db.scalar(select(IssueExternalIdentity)) is None


@pytest.mark.parametrize("ambiguous", [True, False])
async def test_no_guess_on_ambiguous_or_absent_designation(
    target, authenticated_client, sec_db, ambiguous
):
    reader, series, issue = target
    client = authenticated_client
    choice = await search(client, series)
    assert (await post(client, series, action="confirm", **choice)).status_code == 200
    titles = ("Book #1A", "Book #01A") if ambiguous else ("Book #1", "Book Annual #1")
    reader.catalog.side_effect = [
        LocgPausedError(5),
        CatalogPage(
            series_id=42,
            offset=0,
            items=tuple(Publication(id=i, title=title) for i, title in enumerate(titles, 1)),
            total=2,
        ),
    ]
    paused = await post(client, issue, action="candidates", parent_id="42")
    assert paused.status_code == 429
    reader.catalog.assert_awaited_once()
    response = await post(client, issue, action="candidates", parent_id="42")
    if ambiguous:
        assert response.status_code == 409
        assert "more than one primary" in response.text
    else:
        assert response.json() == {"next_page": None, "results": []}
    async with sec_db() as session:
        assert await session.scalar(select(IssueExternalIdentity)) is None


async def test_group_counts_are_optional_and_cannot_invalidate_a_review(
    target, authenticated_client, sec_app
):
    reader, series, _ = target
    client = authenticated_client
    reader.standard_series.return_value = SeriesPage(
        items=(SeriesHit(id=42, title="Book", year=2010, issue_count=265),), total=1
    )
    found = (await post(client, series, action="search", query="Book")).json()
    reader.standard_series.assert_not_awaited()
    choice = await reviewed(client, series, external_id="42", query="Book")
    ticket = found["count_ticket"]
    assert ticket
    assert await sec_app.state.locg_discovery.series_counts(ticket) == {42: 265}
    cached = (await post(client, series, action="search", query="Book")).json()
    assert cached["results"][0]["issue_count"] == 265
    assert not cached["count_ticket"]
    assert (await post(client, series, action="confirm", **choice)).status_code == 200
    reader.catalog.assert_not_awaited()
    reader.standard_series.assert_awaited_once_with("Book")


@pytest.mark.parametrize("unavailable", [False, True])
async def test_detail_lookup_is_optional_exact_cached_and_does_not_change_the_link(
    target, authenticated_client, unavailable
):
    from pullbox.providers.metadata.locg import IssueDetails

    reader, series, issue = target
    client = authenticated_client
    if unavailable:
        reader.issue_details.side_effect = LocgPausedError(120)
    else:
        reader.issue_details.return_value = IssueDetails(
            page_count=28, release_date="2011-02-09", price="$4.99"
        )
    selection = dict(parent_id="42", external_id="74")
    assert (await post(client, issue, action="details", **selection)).status_code == 409
    choice = await search(client, series)
    assert (await post(client, series, action="confirm", **choice)).status_code == 200
    await post(client, issue, action="candidates", parent_id="42")
    assert (await post(client, issue, action="details", **selection)).status_code == 409
    await post(client, issue, action="candidates", parent_id="42", page=2)
    for parent, key in [("43", "74"), ("42", "72"), ("42", "73")]:
        assert (
            await post(client, issue, action="details", parent_id=parent, external_id=key)
        ).status_code == 409
    checked = await reviewed(client, issue, **selection)
    reader.issue_details.assert_not_awaited()
    for _ in range(2):
        response = await post(client, issue, action="details", **selection)
        assert response.status_code == 200, response.text
        assert response.json() == (
            {}
            if unavailable
            else {"release_date": "2011-02-09", "page_count": 28, "price": "$4.99"}
        )
    reader.issue_details.assert_awaited_once()
    assert reader.issue_details.await_args.args[0] == 42
    assert reader.issue_details.await_args.args[1].id == 74
    assert (await post(client, issue, action="confirm", **checked)).status_code == 200


async def test_expired_catalog_cannot_fetch_details(target, authenticated_client, sec_app):
    reader, series, issue = target
    now = 0
    sec_app.state.locg_discovery = LocgDiscovery(reader, clock=lambda: now)
    client = authenticated_client
    choice = await search(client, series)
    assert (await post(client, series, action="confirm", **choice)).status_code == 200
    for page in (1, 2):
        assert (
            await post(client, issue, action="candidates", parent_id="42", page=page)
        ).status_code == 200
    now = 86400
    assert (
        await post(client, issue, action="details", parent_id="42", external_id="74")
    ).status_code == 409
    reader.issue_details.assert_not_awaited()
