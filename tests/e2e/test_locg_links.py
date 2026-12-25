"""Existing series and issues use the shared provider picker, without live lookups."""

import asyncio
from datetime import date
from threading import Event
from unittest.mock import AsyncMock

import pytest
from playwright.sync_api import expect

from pullbox.api.v1 import locg_links
from pullbox.providers.metadata.locg import (
    CatalogPage,
    IssueDetails,
    LocgDiscovery,
    Publication,
    PublicationPage,
    SeriesHit,
    SeriesPage,
)
from tests.e2e.pages.provider_link import click_with_spinner
from tests.e2e.pages.series_detail import open_sync_activity
from tests.e2e.test_locg_refresh import catalog_worker
from tests.e2e.test_locg_refresh import live_server as live_server

pytestmark = pytest.mark.e2e


def test_review_linked_locg_printings(authed_page, seeded_server, monkeypatch):
    from pullbox.database import get_session_factory
    from pullbox.models import Issue, Series
    from pullbox.models.issue import IssueType
    from pullbox.models.metadata_identity import SeriesExternalIdentity
    from pullbox.models.series import SeriesType

    title = "The Joker: Death of the Family"

    async def create_book():
        async with get_session_factory().begin() as db:
            series = Series(
                title=title,
                sort_title=title,
                year_start=2013,
                series_type=SeriesType.VOLUME,
                issue_count=1,
            )
            db.add(series)
            await db.flush()
            db.add(
                SeriesExternalIdentity(
                    series_id=series.id,
                    identity_namespace="locg",
                    external_id="107949",
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
            book = Issue(
                series_id=series.id,
                issue_number=1,
                issue_number_text="1",
                issue_type=IssueType.TPB,
                store_date=date(2013, 10, 16),
            )
            db.add(book)
            await db.flush()
            return book.id

    iid = seeded_server.run_on_server(create_book())
    reader = AsyncMock()
    reader.catalog.return_value = CatalogPage(
        series_id=107949,
        total=2,
        offset=0,
        items=(
            Publication(
                id=4150415, title=title + " TP", slug="book-tp", store_date=date(2014, 4, 16)
            ),
            Publication(
                id=9202616, title=title + " HC", slug="book-hc", store_date=date(2013, 10, 16)
            ),
        ),
    )
    discovery = LocgDiscovery(reader)
    monkeypatch.setattr(locg_links, "get_discovery", lambda request: discovery)
    page = authed_page
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(f"{seeded_server}/issues/{iid}#link-provider=locg")
    dialog = page.get_by_role("dialog", name="Link issue metadata provider")
    dialog.get_by_role("button", name="Browse provider issues").click()
    expect(dialog.get_by_role("link", name=title + " TP", exact=True)).to_have_attribute(
        "href", "https://leagueofcomicgeeks.com/comic/4150415/book-tp"
    )
    expect(dialog.get_by_role("link", name=title + " HC")).to_be_visible()
    expect(dialog.get_by_text("Matching number").filter(visible=True)).to_have_count(0)
    dialog.get_by_role("button", name="Review " + title + " HC").click()
    expect(dialog).to_contain_text("Hardcover")
    expect(dialog).to_contain_text("TPB")
    expect(dialog).to_contain_text("Check the binding")
    dialog.get_by_role("button", name="Back to matches").click()
    dialog.get_by_role("button", name="Review " + title + " TP").click()
    expect(dialog).to_contain_text("Trade paperback")
    for day in ("2013-10-16", "2014-04-16"):
        expect(dialog).to_contain_text(
            page.evaluate("day => window._pb.formatCalendarDate(day)", day)
        )
    expect(dialog).not_to_contain_text("undefined")
    dialog.get_by_role("button", name="Link this edition").click()
    expect(dialog).not_to_be_visible()
    expect(page.get_by_role("link", name="LOCG 4150415")).to_be_visible()
    reader.catalog.assert_awaited_once_with(107949, 0)
    reader.issue_details.assert_not_awaited()
    assert not errors


@pytest.mark.parametrize("from_issue", [True, False])
def test_link_standalone_book_and_preview_publication_unlink(
    authed_page, seeded_server, monkeypatch, from_issue
):
    from pullbox.database import get_session_factory
    from pullbox.models import Issue, Series
    from pullbox.models.series import SeriesType
    from pullbox.ui import series_routes

    async def create_book():
        async with get_session_factory().begin() as db:
            book = Series(
                title="Marvel Weddings",
                sort_title="Marvel Weddings",
                series_type=SeriesType.TPB,
                year_start=2005,
                issue_count=1,
            )
            db.add(book)
            await db.flush()
            issue = Issue(series_id=book.id, issue_number=1, issue_number_text="1")
            db.add(issue)
            await db.flush()
            return book.id, issue.id

    sid, iid = seeded_server.run_on_server(create_book())
    publication_id = 674 if from_issue else 74
    reader = AsyncMock()
    reader.series.return_value = SeriesPage(
        total=2,
        items=(
            SeriesHit(id=42, title="Marvel Weddings", year=1988, slug="marvel-weddings"),
            SeriesHit(id=43, title="Marvel Weddings Special", year=1989),
        ),
    )
    reader.publications.return_value = PublicationPage(
        series_id=42,
        total=1,
        items=(
            Publication(
                id=publication_id,
                title="Marvel Weddings TPB",
                year=2005,
                slug="marvel-weddings-tpb",
                store_date=date(2005, 3, 15),
            ),
        ),
    )
    discovery = LocgDiscovery(reader)
    monkeypatch.setattr(locg_links, "get_discovery", lambda request: discovery)
    monkeypatch.setattr(series_routes, "locg_reader", lambda request, source: discovery)
    page = authed_page
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    card = page.get_by_test_id("series-metadata-links")
    issue_card = page.get_by_test_id("issue-metadata-links")
    if from_issue:
        page.goto(f"{seeded_server}/issues/{iid}")
        issue_card.get_by_role("button", name="Link provider", exact=True).click()
        dialog = page.get_by_role("dialog", name="Link issue metadata provider", exact=True)
        dialog.get_by_role("button", name="Choose LOCG edition").click(timeout=5000)
        expect(page).to_have_url(f"{seeded_server}/issues/{iid}")
        expect(dialog.get_by_label("Series title")).to_have_value("Marvel Weddings")
        expect(
            dialog.get_by_role("button", name="Show editions for Marvel Weddings", exact=True)
        ).to_be_visible()
        dialog.get_by_role("button", name="Back to providers").click()
        dialog.get_by_role("button", name="Choose LOCG edition").click()
    else:
        page.goto(f"{seeded_server}/series/{sid}#link-provider=locg")
        dialog = page.get_by_role("dialog", name="Link metadata provider", exact=True)
        expect(dialog.locator("#series-link-source-trigger")).to_contain_text("LOCG")
        dialog.get_by_role("button", name="Search provider").click()
    click_with_spinner(
        dialog,
        dialog.get_by_role("button", name="Show editions for Marvel Weddings", exact=True),
        f"**/series/{sid}/metadata-links/locg/search",
        "Loading editions",
    )
    link = dialog.get_by_role("link", name="Marvel Weddings TPB", exact=True)
    url = f"https://leagueofcomicgeeks.com/comic/{publication_id}/marvel-weddings-tpb"
    expect(link).to_have_attribute("href", url)
    expect(link).to_have_attribute("rel", "noopener noreferrer")
    page.context.route(
        url, lambda route: route.fulfill(body="Book preview", content_type="text/html")
    )
    with page.context.expect_page() as opened:
        link.click()
    expect(opened.value).to_have_url(url)
    opened.value.close()
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="Review Marvel Weddings TPB").click(timeout=5000)
    expect(dialog).to_contain_text("Confirm this is the same edition")
    expect(dialog).to_contain_text("Trade paperback")
    expect(dialog).to_contain_text("TPB · 1 issue")
    expect(dialog).to_contain_text(page.evaluate("window._pb.formatCalendarDate('2005-03-15')"))
    dialog.get_by_role(
        "button", name="Link this edition" if from_issue else "Link this series"
    ).click()
    expect(dialog).not_to_be_visible()
    label = f"LOCG {publication_id}"
    if from_issue:
        expect(page).to_have_url(f"{seeded_server}/issues/{iid}")
        expect(issue_card.get_by_role("link", name=label, exact=True)).to_be_visible()
    page.goto(f"{seeded_server}/series/{sid}")
    expect(card.get_by_role("link", name="LOCG 42", exact=True)).to_have_attribute(
        "href", "https://leagueofcomicgeeks.com/comics/series/42/marvel-weddings"
    )
    expect(card.locator(f'a[href="{url}"]')).to_have_count(0)
    expect(card.locator("[data-provider-row]").filter(has_text="LOCG 42")).not_to_contain_text(
        str(publication_id)
    )
    card.get_by_role("button", name="Unlink LOCG 42").click()
    unlink = page.get_by_role("dialog", name="Unlink series provider")
    expect(unlink).to_contain_text("No comic file.")
    expect(unlink).not_to_contain_text("Series files")
    unlink.get_by_role("button", name="Cancel").click()
    page.goto(f"{seeded_server}/issues/{iid}")
    expect(issue_card.get_by_role("link", name=label, exact=True)).to_have_attribute("href", url)
    reader.publications.assert_awaited_once_with("", 42)
    reader.catalog.assert_not_awaited()
    assert not errors


def test_add_series_more_locg_search_results(authed_page, seeded_server, monkeypatch):
    from pullbox.ui import series_routes

    reader = AsyncMock()
    reader.series.side_effect = [
        SeriesPage(items=(SeriesHit(id=112, title="Alpha", issue_count=3),), total=1, more=True),
        SeriesPage(items=(SeriesHit(id=113, title="Earth", issue_count=5),), total=1),
    ]
    discovery = LocgDiscovery(reader)
    monkeypatch.setattr(series_routes, "locg_reader", lambda request, source: discovery)
    page = authed_page
    page.goto(f"{seeded_server}/series/add?source=locg&q=Earth")
    more = page.get_by_role("button", name="Load more LOCG results")
    expect(more).to_be_visible()
    reader.series.assert_awaited_once()
    more.click()
    expect(page.locator("#metadata-result-locg-series-113")).to_be_visible()
    expect(page.locator("#metadata-result-locg-series-112")).to_be_visible()
    expect(more).to_be_hidden()
    assert reader.series.await_count == 2
    reader.publications.assert_not_awaited()
    reader.catalog.assert_not_awaited()


def test_link_series_locg_pages_and_saved_release(authed_page, seeded_server, monkeypatch):
    from datetime import UTC, datetime

    from pullbox.database import get_session_factory
    from pullbox.models import Issue, Series
    from pullbox.models.whats_new import WhatsNewCacheKind, WhatsNewReleaseCache
    from pullbox.ui import series_routes

    async def seed():
        async with get_session_factory().begin() as db:
            series = Series(title="Of the Earth", sort_title="Of the Earth", year_start=2026)
            db.add(series)
            await db.flush()
            db.add(Issue(series_id=series.id, issue_number=1, store_date=date(2026, 6, 1)))
            item = {
                "title": f"{series.title} #1",
                "issue_number": "1",
                "store_date": "2026-06-01",
                "series": {
                    "title": series.title,
                    "locg_series_id": 206998,
                    "locg_url": "https://leagueofcomicgeeks.com/comics/series/206998/of-the-earth",
                },
                "locg_series_id": 206998,
                "locg_issue_id": 90001,
                "locg_url": "https://leagueofcomicgeeks.com/comic/90001/of-the-earth-1",
            }
            now = datetime.now(UTC)
            db.add(
                WhatsNewReleaseCache(
                    cache_kind=WhatsNewCacheKind.CURRENT_WEEK,
                    cache_key="week:link",
                    payload={"issues": [item]},
                    fetched_at=now,
                    last_successful_refresh_at=now,
                )
            )
            return series.id, series.title

    sid, title = seeded_server.run_on_server(seed())
    reader = AsyncMock()
    reader.series.side_effect = [
        SeriesPage(
            items=tuple(SeriesHit(id=i, title=f"Alpha {i}") for i in range(1, 22)),
            total=21,
            more=True,
        ),
        SeriesPage(items=(SeriesHit(id=206998, title=title, year=2026),), total=1),
    ]
    discovery = LocgDiscovery(reader)
    monkeypatch.setattr(locg_links, "get_discovery", lambda request: discovery)
    monkeypatch.setattr(series_routes, "locg_reader", lambda request, source: discovery)
    page = authed_page
    page.goto(f"{seeded_server}/series/{sid}#link-provider=locg")
    dialog = page.get_by_role("dialog", name="Link metadata provider", exact=True)
    dialog.get_by_role("button", name="Search provider").click()
    expect(dialog.get_by_text("Cached from What's New", exact=False)).to_be_visible()
    dialog.get_by_role("button", name="Next", exact=True).click()
    expect(dialog.get_by_text("Page 2", exact=True)).to_be_visible()
    reader.series.assert_awaited_once()
    more = dialog.get_by_role("button", name="Load more LOCG results")
    more.click()
    expect(more).to_be_hidden()
    expect(dialog).not_to_contain_text("Cached from What's New")
    expect(dialog).to_contain_text("22 results")
    dialog.get_by_role("button", name=f"Review {title}").click()
    expect(dialog.get_by_role("button", name="Link this series")).to_be_visible()
    assert reader.series.await_count == 2
    reader.standard_series.assert_not_awaited()
    reader.catalog.assert_not_awaited()


def test_series_link_reports_matches_and_only_refreshes_the_linked_issue(
    authed_page, seeded_server, monkeypatch
):
    from sqlalchemy import update

    from pullbox.database import get_session_factory
    from pullbox.models import Issue
    from pullbox.ui import series_routes

    async def date_first_issue():
        async with get_session_factory().begin() as db:
            await db.execute(
                update(Issue)
                .where(Issue.series_id == 2, Issue.issue_number == 1)
                .values(store_date=date(2024, 1, 1))
            )

    seeded_server.run_on_server(date_first_issue())
    reader = AsyncMock(spacing_remaining=15)
    reader.issue_details.return_value = IssueDetails(description="Issue one")
    parent = SeriesHit(id=43, title="Batman Beyond", year=2015, issue_count=2)
    reader.series.return_value = reader.standard_series.return_value = SeriesPage(
        items=(parent,), total=1
    )
    reader.catalog.side_effect = [
        CatalogPage(
            series_id=43,
            offset=0,
            total=2,
            more=True,
            items=(
                Publication(
                    id=71,
                    title="Batman Beyond #1",
                    slug="batman-beyond-1",
                    store_date=date(2024, 1, 1),
                ),
            ),
        ),
        CatalogPage(
            series_id=43,
            offset=1,
            total=2,
            items=(Publication(id=72, title="Batman Beyond #2", slug="batman-beyond-2"),),
        ),
    ]
    discovery = LocgDiscovery(reader)
    advance = catalog_worker(monkeypatch, seeded_server, discovery)
    monkeypatch.setattr(locg_links, "get_discovery", lambda request: discovery)
    monkeypatch.setattr(series_routes, "locg_reader", lambda request, source: discovery)
    page = authed_page
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(f"{seeded_server}/series/2")
    card = page.get_by_test_id("series-metadata-links")
    card.get_by_role("button", name="Link provider", exact=True).click()
    dialog = page.get_by_role("dialog", name="Link metadata provider", exact=True)
    trigger = dialog.locator("#series-link-source-trigger")
    if "LOCG" not in trigger.inner_text():
        trigger.click()
        page.get_by_role("option", name="LOCG (experimental)").click()
    dialog.get_by_role("button", name="Search provider").click()
    dialog.get_by_role("button", name="Review Batman Beyond").click()
    reader.catalog.assert_not_awaited()
    dialog.get_by_role("button", name="Link this series").click()
    activity = open_sync_activity(page, 2)
    expect(activity).to_contain_text("1 of 2 catalog entries")
    expect(card.get_by_test_id("series-sync-status")).to_be_hidden()
    expect(card.get_by_text("Checking existing issues.", exact=False)).to_be_hidden()
    activity.get_by_role("button", name="Pause", exact=True).click()
    expect(activity.get_by_role("button", name="Resume", exact=True)).to_be_visible()
    page.reload()
    activity = open_sync_activity(page, 2)
    expect(activity).to_contain_text("Paused")
    expect(card.get_by_test_id("series-sync-status")).to_be_hidden()
    reader.catalog.assert_awaited_once_with(43, 0)
    reader.issue_details.assert_not_awaited()
    advance()
    activity.get_by_role("button", name="Resume", exact=True).click()
    page.get_by_test_id("header-activity").locator(":scope > button").click()
    expect(card.get_by_test_id("series-sync-status")).to_have_attribute(
        "data-phase", "finished", timeout=15000
    )
    expect(card.get_by_text("LOCG linked 1 existing issue.")).to_be_hidden()
    card.get_by_role("button", name="Review unlinked issues (2)").click()
    expect(card.get_by_role("link", name="Issue #1", exact=True)).to_have_count(0)
    card.get_by_role("link", name="Issue #2", exact=True).click()
    picker = page.get_by_role("dialog", name="Link issue metadata provider", exact=True)
    expect(picker).to_be_visible()
    expect(picker.locator("#issue-link-source-trigger")).to_contain_text("LOCG")
    assert [c.args for c in reader.catalog.await_args_list] == [(43, 0), (43, 1)]
    reader.issue_details.assert_awaited_once()
    assert reader.issue_details.await_args.args[1].id == 71
    assert not errors


def test_link_locg_series_then_issue(authed_page, seeded_server, monkeypatch):
    from pullbox.ui import series_routes

    reader = AsyncMock(spacing_remaining=22)
    reader.standard_series.return_value = SeriesPage(
        items=(SeriesHit(id=42, title="Batman", year=2016, issue_count=265),), total=1
    )
    allow_details = Event()

    async def details(series_id, row):
        assert await asyncio.to_thread(allow_details.wait, 10)
        return IssueDetails(page_count=28, price="$4.99", release_date="2016-06-15")

    reader.issue_details.side_effect = details
    reader.series.return_value = SeriesPage(
        items=(SeriesHit(id=42, title="Batman", year=2016, slug="batman"),), total=1
    )
    reader.catalog.side_effect = [
        CatalogPage(
            series_id=42,
            offset=0,
            items=(Publication(id=2, title="Batman #2"),),
            total=3,
            more=True,
        ),
        CatalogPage(
            series_id=42,
            offset=1,
            items=(Publication(id=3, title="Batman #3"),),
            total=3,
            more=True,
        ),
        CatalogPage(
            series_id=42,
            offset=2,
            items=(Publication(id=1, title="Batman #1", year=2016, slug="batman-1"),),
            total=3,
        ),
    ]
    discovery = LocgDiscovery(reader)
    catalog_worker(monkeypatch, seeded_server, discovery)
    monkeypatch.setattr(locg_links, "get_discovery", lambda request: discovery)
    monkeypatch.setattr(series_routes, "locg_reader", lambda request, source: discovery)
    page = authed_page
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    for kind, path, heading, submit, review, external_id in [
        ("series", "series", "Link metadata provider", "Search provider", "Review Batman", "42"),
        (
            "issue",
            "issues",
            "Link issue metadata provider",
            "Browse provider issues",
            "Review issue 1",
            "1",
        ),
    ]:
        page.goto(f"{seeded_server}/{path}/1")
        card = page.get_by_test_id(kind + "-metadata-links")
        card.get_by_role("button", name="Link provider", exact=True).click()
        dialog = page.get_by_role("dialog", name=heading, exact=True)
        trigger = dialog.locator("#" + kind + "-link-source-trigger")
        expect(trigger).to_be_visible()
        if "LOCG" not in trigger.inner_text():
            trigger.click()
            page.get_by_role("option", name="LOCG (experimental)").click(timeout=4000)
        dialog.get_by_role("button", name=submit, exact=True).click()
        summary = "265 issues" if kind == "series" else "28 pages"
        if kind == "issue":
            page.evaluate("window._pb.config.dateFormat = 'YYYY-MM-DD'")
            expect(dialog).to_contain_text("2 of 3 catalog entries")
            dialog.get_by_role("button", name="Pause catalog").click()
            dialog.get_by_role("button", name="Resume catalog").click()
            expect(dialog.get_by_test_id("issue-link-results")).to_contain_text(
                "Loading details..."
            )
        else:
            expect(dialog.get_by_test_id("series-link-results")).to_contain_text(summary)
        resource = "comic/1/batman-1" if kind == "issue" else "comics/series/42/batman"
        link = dialog.get_by_test_id(kind + "-link-results").get_by_role("link")
        expect(link).to_have_attribute("href", "https://leagueofcomicgeeks.com/" + resource)
        expect(link).to_have_attribute("target", "_blank")
        dialog.get_by_role("button", name=review, exact=True).click(timeout=5000)
        expect(dialog.get_by_test_id(kind + "-link-review")).to_contain_text("LOCG " + external_id)
        if kind == "issue":
            expect(dialog.get_by_role("button", name="Link this issue", exact=True)).to_be_enabled()
            allow_details.set()
            expect(dialog.get_by_test_id("issue-link-review")).to_contain_text("2016-06-15")
            expect(dialog.get_by_test_id("issue-link-results")).to_contain_text("$4.99")
        expect(dialog.get_by_test_id(kind + "-link-review")).to_contain_text(summary)
        dialog.get_by_role("button", name="Link this " + kind, exact=True).click()
        expect(dialog).not_to_be_visible()
        expect(card).to_contain_text("LOCG " + kind + " linked")
        if kind == "series":
            activity = open_sync_activity(page, 1)
            expect(activity).to_contain_text("1 of 3 catalog entries")
            expect(card.get_by_test_id("series-sync-status")).to_be_hidden()
            reader.catalog.assert_awaited_once_with(42, 0)
            activity.get_by_role("button", name="Cancel", exact=True).click()
            expect(card.get_by_test_id("series-sync-status")).to_have_attribute(
                "data-phase", "cancelled"
            )
        page.reload()
        expect(card).to_contain_text("LOCG " + external_id)
        if kind == "series":
            expect(
                card.locator('a[href="https://leagueofcomicgeeks.com/comics/series/42/batman"]')
            ).to_be_visible()
    reader.series.assert_awaited_once()
    reader.standard_series.assert_awaited_once()
    reader.issue_details.assert_awaited_once()
    assert [c.args for c in reader.catalog.await_args_list] == [(42, 0), (42, 1), (42, 2)]
    reader.publications.assert_not_awaited()
    assert not errors
