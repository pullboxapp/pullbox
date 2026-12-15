"""Existing series and issues use the shared provider picker, without live lookups."""

import asyncio
from threading import Event
from unittest.mock import AsyncMock

import pytest
from playwright.sync_api import expect

from pullbox.api.v1 import locg_links
from pullbox.providers.metadata.locg import (
    CatalogPage,
    LocgDiscovery,
    Publication,
    SeriesHit,
    SeriesPage,
)

pytestmark = pytest.mark.e2e


def test_link_locg_series_then_issue(authed_page, seeded_server, monkeypatch):
    from pullbox.providers.metadata.locg import IssueDetails
    from pullbox.ui import series_routes

    reader = AsyncMock()
    reader.standard_series.return_value = SeriesPage(
        items=(SeriesHit(id=42, title="Batman", year=2016, issue_count=265),), total=1
    )
    allow_details = Event()

    async def details(series_id, row):
        assert await asyncio.to_thread(allow_details.wait, 10)
        return IssueDetails(page_count=28, price="$4.99", release_date="2016-06-15")

    reader.issue_details.side_effect = details
    reader.series.return_value = SeriesPage(
        items=(SeriesHit(id=42, title="Batman", year=2016),), total=1
    )
    reader.catalog.side_effect = [
        CatalogPage(
            series_id=42,
            offset=0,
            items=(Publication(id=2, title="Batman #2"),),
            total=2,
            more=True,
        ),
        CatalogPage(
            series_id=42,
            offset=1,
            items=(Publication(id=1, title="Batman #1", year=2016, slug="batman-1"),),
            total=2,
        ),
    ]
    discovery = LocgDiscovery(reader)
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
            expect(dialog.get_by_test_id("issue-link-results")).to_contain_text(
                "Loading details..."
            )
        else:
            expect(dialog.get_by_test_id("series-link-results")).to_contain_text(summary)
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
        page.reload()
        expect(card).to_contain_text("LOCG " + external_id)
    reader.series.assert_awaited_once()
    reader.standard_series.assert_awaited_once()
    reader.issue_details.assert_awaited_once()
    assert reader.catalog.await_count == 2
    reader.publications.assert_not_awaited()
    assert not errors
