"""Both interactive refresh actions work for a verified LOCG-only series."""

from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from playwright.sync_api import expect

from pullbox.api.v1 import locg_links
from pullbox.database import get_session_factory
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.providers.metadata.locg import (
    CatalogPage,
    IssueDetails,
    LocgDiscovery,
    Publication,
    SeriesHit,
    SeriesPage,
)
from pullbox.services import series_provider_sync as sync
from tests.e2e.conftest import _running_live_server
from tests.e2e.pages.series_detail import open_sync_activity

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def live_server(browser_name):
    # Each browser confirms the same provider IDs in its own disposable library.
    with _running_live_server() as url:
        yield url


def catalog_worker(monkeypatch, server, discovery):
    """Drive the real worker's cooldown clock alongside the fake browser clock."""
    queues = []

    def reader(queue):
        if not queues:
            queues.append(queue)
        return discovery

    class Clock(datetime):
        elapsed = timedelta()

        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + cls.elapsed

    def advance():
        Clock.elapsed += timedelta(seconds=31)
        server.loop.call_soon_threadsafe(queues[0].changed.set)

    monkeypatch.setattr(sync.SeriesSyncQueue, "_reader", property(reader))
    monkeypatch.setattr(sync, "datetime", Clock)
    return advance


def test_locg_refresh_buttons(authed_page, seeded_server, monkeypatch):
    day = date(2025, 9, 24)

    async def seed():
        async with get_session_factory().begin() as db:
            series = Series(title="Test Monthly", sort_title="test monthly", issue_count=2)
            db.add(series)
            await db.flush()
            first = Issue(series_id=series.id, issue_number=1, issue_number_text="1")
            db.add(first)
            db.add(
                Issue(series_id=series.id, issue_number=2, issue_number_text="2", store_date=day)
            )
            await db.flush()
            attrs = dict(
                identity_namespace="locg",
                verification_state="verified",
                evidence_kind="user_selection",
            )
            db.add(SeriesExternalIdentity(series_id=series.id, external_id="42", **attrs))
            db.add(IssueExternalIdentity(issue_id=first.id, external_id="51", **attrs))
            return series.id, first.id

    sid, iid = seeded_server.run_on_server(seed())
    reader = AsyncMock(spacing_remaining=30)
    reader.catalog.side_effect = [
        CatalogPage(
            series_id=42,
            offset=0,
            total=4,
            more=True,
            items=(Publication(id=51, title="Test Monthly #1", slug="test-monthly-1"),),
        ),
        CatalogPage(
            series_id=42,
            offset=1,
            total=4,
            more=True,
            items=(
                Publication(id=52, title="Test Monthly #2", slug="test-monthly-2", store_date=day),
            ),
        ),
        CatalogPage(
            series_id=42,
            offset=2,
            total=4,
            items=(
                Publication(id=53, title="Test Monthly #2 variant", variant_of=52),
                Publication(id=54, title="Test Monthly #3", slug="test-monthly-3"),
            ),
        ),
    ]
    reader.series.return_value = SeriesPage(
        items=(SeriesHit(id=42, title="Test Monthly", year=2025, publisher="Test Press"),),
        total=1,
    )
    reader.issue_details.return_value = IssueDetails(description="Selected issue summary")
    discovery = LocgDiscovery(reader)
    monkeypatch.setattr(locg_links, "get_discovery", lambda request: discovery)
    advance = catalog_worker(monkeypatch, seeded_server, discovery)
    page = authed_page
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(f"{seeded_server}/series/{sid}")
    page.get_by_test_id("series-action-refresh").click()
    card = page.get_by_test_id("series-metadata-links")
    activity = open_sync_activity(page, sid)
    expect(activity).to_contain_text("1 of 4 catalog entries")
    expect(card.get_by_test_id("series-sync-status")).to_be_hidden()
    advance()
    expect(activity).to_contain_text("2 of 4 catalog entries", timeout=15000)
    reader.series.assert_not_awaited()
    reader.issue_details.assert_not_awaited()
    activity.get_by_role("button", name="Pause", exact=True).click()
    expect(activity.get_by_role("button", name="Resume", exact=True)).to_be_visible()
    advance()
    assert reader.catalog.await_count == 2
    with page.expect_response("**/utilities/jobs/*/resume") as refreshed:
        activity.get_by_role("button", name="Resume", exact=True).click()
    assert refreshed.value.ok, refreshed.value.text()
    page.get_by_test_id("header-activity").locator(":scope > button").click()
    expect(page.get_by_text("Test Press", exact=True).first).to_be_visible(timeout=15000)
    expect(card.get_by_test_id("series-sync-status")).to_have_attribute("data-phase", "finished")
    expect(card.get_by_text("LOCG linked 1 existing issue.")).to_be_hidden()
    expect(card.get_by_text("Series partially refreshed.")).not_to_be_visible()

    async def saved_count():
        async with get_session_factory()() as db:
            return (await db.get(Series, sid)).issue_count

    assert seeded_server.run_on_server(saved_count()) == 3
    assert [c.args[1].id for c in reader.issue_details.await_args_list] == [51, 52, 54]
    reader.issue_details.reset_mock()
    page.goto(f"{seeded_server}/issues/{iid}")
    card = page.get_by_test_id("issue-metadata-links")
    with page.expect_response("**/refresh-metadata") as refreshed:
        card.get_by_role("button", name="Refresh metadata").click()
    assert refreshed.value.ok, refreshed.value.text()
    expect(page.get_by_text("Selected issue summary", exact=True).first).to_be_visible()
    card.get_by_role("button", name="Edit metadata", exact=True).click()
    editor = page.get_by_role("dialog", name="Edit issue metadata")
    summary = editor.get_by_role("group", name="Summary", exact=True)
    expect(summary.get_by_text("Saved source: LOCG", exact=True)).to_be_visible()
    reader.issue_details.assert_awaited_once()
    assert [c.args for c in reader.catalog.await_args_list] == [(42, 0), (42, 1), (42, 2)]
    assert not errors
