"""A series owner can distinguish fallback, failure and a healthy retry."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

import pytest
from playwright.sync_api import expect

from pullbox.providers.metadata.comicvine import ComicVineError, ComicVineProvider
from tests.e2e.pages.series_detail import background_refresh, open_sync_activity
from tests.e2e.test_series_refresh_priority import _linked_catalogs, _priority_controls
from tests.e2e.whats_new_upgrade import legacy_snapshot
from tests.e2e.whats_new_upgrade import seeded_server as seeded_server
from tests.e2e.whats_new_upgrade import upgraded_library as upgraded_library

pytestmark = pytest.mark.e2e


def test_series_refresh_reports_only_actionable_outages(
    authed_page, upgraded_library, tmp_path, monkeypatch
):
    page = authed_page
    url, (database, folder, original) = upgraded_library
    catalog = _linked_catalogs(database, tmp_path, monkeypatch)
    _priority_controls(page, url, catalog)(True)
    page.goto(f"{url}/series/27")
    card = page.get_by_test_id("series-metadata-links")

    def refresh():
        return background_refresh(page, 27)["sidecar_counts"]

    def saved():
        with closing(sqlite3.connect(database)) as db:
            return (
                db.execute("SELECT description,issue_count FROM series WHERE id=27").fetchone(),
                db.execute(
                    "SELECT revision,snapshot_json FROM series_metadata_baselines WHERE series_id=27"
                ).fetchone(),
                db.execute(
                    "SELECT source,revision FROM series_catalog_checkpoints WHERE series_id=27 ORDER BY source"
                ).fetchall(),
            )

    refresh()
    assert saved()[0] == ("GCD series notes", 1)
    expect(card.get_by_text("Series partially refreshed.", exact=True)).not_to_be_visible()
    missing = catalog.rename(tmp_path / "offline.db")
    refresh()
    assert legacy_snapshot(database, folder) == original
    assert saved()[0] == ("GCD series notes", 1)
    assert (
        next(
            o["source"] for o in json.loads(saved()[1][1])["origins"] if o["field"] == "description"
        )
        == "gcd_local"
    )
    warning = card.get_by_role("status").filter(has_text="Series partially refreshed.")
    expect(warning).to_contain_text("GCD Local:")
    expect(warning).to_contain_text("Metadata settings")
    expect(warning).not_to_contain_text("ComicVine")
    assert "GCD" not in page.url and catalog.name not in page.url
    assert not page.evaluate("window.history.state?.pullboxSeriesRefresh")

    page.goto(f"{url}/settings?tab=metadata")
    control = page.get_by_role("switch", name="Synchronize series.json")
    control.locator("..").click()
    with page.expect_response("**/api/v1/config") as configured:
        page.get_by_role("button", name="Save refresh settings").click()
    assert configured.value.ok
    page.goto(f"{url}/series/27")
    assert refresh() == {"updated": 1, "current": 0, "blocked": 0}
    expect(warning).to_contain_text("GCD Local:")
    expect(card.get_by_text("series.json folders:", exact=False)).to_be_hidden()
    expect(card.get_by_role("button", name="Review series.json folders")).to_be_hidden()
    rows, files = after = legacy_snapshot(database, folder)
    assert (
        rows == original[0]
        and files["Legacy Series 001.cbz"] == original[1]["Legacy Series 001.cbz"]
    )
    published = json.loads((folder / "series.json").read_bytes())
    assert published["custom"] == "keep this field"
    assert published["pullbox"]["snapshot"]["values"]["description"] == "GCD series notes"
    baseline = saved()
    transport = ComicVineProvider._request

    async def timeout(self, endpoint, params=None):
        raise ComicVineError(504, "private transport detail", timed_out=True)

    monkeypatch.setattr(ComicVineProvider, "_request", timeout)
    failed = background_refresh(page, 27, phase="failed")
    (detail,) = failed["notices"]
    assert (
        "complete issue catalog" in detail
        and "ComicVine API: timed out" in detail
        and "GCD Local:" in detail
    )
    assert "private transport detail" not in detail
    expect(page.get_by_text(detail, exact=True)).to_be_visible()
    expect(warning).not_to_be_visible()
    assert saved() == baseline and legacy_snapshot(database, folder) == after

    attempts = []

    async def restored(self, endpoint, params=None):
        attempts.append(endpoint)
        return await transport(self, endpoint, params)

    monkeypatch.setattr(ComicVineProvider, "_request", restored)
    missing.rename(catalog)
    _priority_controls(page, url, catalog)
    page.goto(f"{url}/series/27")
    with page.expect_response("**/series/27/refresh") as response:
        page.get_by_test_id("series-action-refresh").click()
    assert response.value.status == 202
    run_id = response.value.json()["run_id"]
    panel = page.get_by_test_id("series-sync-status")
    expect(panel).to_have_attribute("data-run-id", run_id)
    activity = open_sync_activity(page, 27)
    expect(activity).to_contain_text("Waiting for Comic Vine API")
    expect(panel).to_be_hidden()
    assert not attempts
    assert saved()[0] == baseline[0]
    assert (
        legacy_snapshot(database, folder)[1]["Legacy Series 001.cbz"]
        == original[1]["Legacy Series 001.cbz"]
    )

    class AfterCooldown(datetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + timedelta(minutes=6)

    # Pause while advancing the two clocks, then wake the same durable run.
    activity.get_by_role("button", name="Pause", exact=True).click()
    resume = activity.get_by_role("button", name="Resume", exact=True)
    expect(resume).to_be_visible()
    assert not attempts
    monkeypatch.setattr("pullbox.services.metadata_account_admission.datetime", AfterCooldown)
    monkeypatch.setattr("pullbox.services.series_provider_sync.datetime", AfterCooldown)
    resume.click()
    page.get_by_test_id("header-activity").locator(":scope > button").click()
    expect(panel).to_have_attribute("data-phase", "finished")
    expect(panel).to_have_attribute("data-run-id", run_id)
    assert attempts == ["/issue/4000-272701/"]
    expect(warning).to_contain_text("ComicVine API: request timed out; try again in")
    expect(warning).not_to_contain_text("GCD Local:")
    attempts.clear()
    counts = refresh()
    assert attempts and counts["blocked"] == 0
    expect(card.get_by_role("status").filter(has_text="Library metadata saved.")).to_be_hidden()
    expect(warning).not_to_be_visible()
    assert saved()[0] == baseline[0]
    healthy = legacy_snapshot(database, folder)
    assert healthy[0] == original[0]
    assert healthy[1]["Legacy Series 001.cbz"] == original[1]["Legacy Series 001.cbz"]
    assert refresh() == {"updated": 0, "current": 1, "blocked": 0}
    expect(card.get_by_text("series.json folders:", exact=False)).to_be_hidden()
    expect(card.get_by_role("button", name="Review series.json folders")).to_be_hidden()
    assert legacy_snapshot(database, folder) == healthy
