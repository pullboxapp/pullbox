"""The same metadata run is controllable from the series and the utility queue."""

from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import expect

from pullbox.database import get_session_factory
from pullbox.services import series_provider_sync as sync
from tests.e2e.pages.utilities import UtilitiesPage

pytestmark = pytest.mark.e2e


async def _deferred_run():
    # Use the real queue, but keep provider I/O out of the browser test.
    async with get_session_factory().begin() as db:
        await sync.enqueue(db, 1, "local", linked=False, before=None)
        row = await sync._row(db, 1)
        work = sync._Work.model_validate(row.payload)
        work.due = datetime.now(UTC) + timedelta(hours=1)
        work.started = True
        work.progress.wait_reason = "Metron rate limit"
        await sync._checkpoint(db, row, work)


def test_metadata_queue_controls_and_series_history_link(authed_page, seeded_server):
    page = authed_page
    seeded_server.run_on_server(_deferred_run())
    utilities = UtilitiesPage(page, seeded_server)
    utilities.goto("queue")
    row = utilities.queue_panel.get_by_test_id("utilities-queue-active-job").filter(
        has_text="Sync metadata: Batman"
    )
    expect(row).to_contain_text("Metron rate limit")
    expect(row.get_by_role("link")).to_have_attribute("href", "/series/1")
    row.get_by_role("button", name="Pause job").click()
    expect(row.get_by_role("button", name="Resume job")).to_be_visible()
    row.get_by_role("link").click()
    page.get_by_role("button", name="Resume sync").click()
    expect(page.get_by_test_id("series-sync-status")).to_contain_text("Metron rate limit")
    utilities.goto("queue")
    row.get_by_role("button", name="Cancel job").click()
    expect(row).to_have_count(0)
    utilities.goto("history")
    history = page.get_by_role("link", name="Sync metadata: Batman").first
    expect(history).to_have_attribute("href", "/series/1")
    expect(history.locator("xpath=ancestor::tr")).to_contain_text("Cancelled")
