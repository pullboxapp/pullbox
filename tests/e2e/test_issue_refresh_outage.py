"""A linked provider outage must not change earned provenance or an owned comic."""

import sqlite3
from contextlib import closing

import pytest
from playwright.sync_api import expect

from pullbox.providers.metadata.comicvine import ComicVineError, ComicVineProvider
from tests.e2e.test_issue_refresh_priority import _linked_owned_issue
from tests.e2e.test_series_refresh_priority import _priority_controls
from tests.e2e.whats_new_upgrade import legacy_snapshot
from tests.e2e.whats_new_upgrade import seeded_server as seeded_server
from tests.e2e.whats_new_upgrade import upgraded_library as upgraded_library

pytestmark = pytest.mark.e2e


def test_issue_refresh_with_missing_preferred_catalog(
    authed_page, upgraded_library, tmp_path, monkeypatch
):
    page = authed_page
    url, (db_path, folder, original) = upgraded_library
    catalog, _ = _linked_owned_issue(db_path, folder, tmp_path, monkeypatch)
    with closing(sqlite3.connect(catalog)) as db, db:
        db.execute(
            "UPDATE gcd_issue SET notes='Preferred summary', on_sale_date='', page_count=1 WHERE id=10"
        )
    change_priority = _priority_controls(page, url, catalog)
    change_priority(True)
    page.goto(f"{url}/issues/37")
    links = page.get_by_test_id("issue-metadata-links")
    button = links.get_by_role("button", name="Refresh metadata", exact=True)

    def refresh():
        with page.expect_response("**/refresh-metadata") as result:
            button.click()
        return result.value

    def field_source(field):
        return (
            links.get_by_role("row")
            .filter(has=page.get_by_role("rowheader", name=field, exact=True))
            .get_by_role("cell")
        )

    assert refresh().ok
    expect(page.get_by_test_id("issue-description-section")).to_contain_text("Preferred summary")
    assert legacy_snapshot(db_path, folder) == original
    page.get_by_role("button", name="Write file metadata", exact=True).click()
    page.get_by_role("button", name="Advanced fields", exact=True).click()
    editor = page.get_by_role("dialog", name="Write file metadata")
    editor.get_by_role("button", name="All fields").click()
    editor.get_by_label("Update Title", exact=True).check()
    editor.get_by_role("button", name="Value source for Title", exact=True).click()
    page.get_by_role("option", name="Enter correction", exact=True).click()
    editor.get_by_label("New Title", exact=True).fill("My title")
    editor.get_by_role("button", name="Update preview", exact=True).click()
    editor.get_by_role("button", name="Apply selected changes", exact=True).click()
    expect(editor.get_by_text("Both metadata files are up to date.", exact=True)).to_be_visible(
        timeout=30000
    )
    editor.get_by_role("button", name="Close", exact=True).click()
    written = legacy_snapshot(db_path, folder)
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT store_date FROM issues WHERE id=37").fetchone() == (None,)

    offline = catalog.rename(tmp_path / "catalog.offline")
    transport = ComicVineProvider._request

    async def updated(self, endpoint, params=None):
        data = await transport(self, endpoint, params)
        if endpoint == "/issue/4000-272701/":
            data["results"]["store_date"] = "2020-01-09"
        return data

    monkeypatch.setattr(ComicVineProvider, "_request", updated)
    result = refresh()
    assert result.ok, result.text()
    assert any(o["source"] == "gcd_local" for o in result.json()["outcomes"])
    page.get_by_test_id("issue-detail-stat-strip").get_by_text("2020-01-09", exact=True).wait_for()
    links.get_by_text("Field Sources", exact=True).click()
    expect(field_source("Store Date")).to_have_text("ComicVine API")
    expect(field_source("Summary")).to_have_text("GCD Local")
    expect(field_source("Title")).to_have_text("Your edit")
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute(
            "SELECT title,description,store_date FROM issues WHERE id=37"
        ).fetchone() == ("My title", "Preferred summary", "2020-01-09")
    assert legacy_snapshot(db_path, folder) == written
    expect(links.get_by_role("status").filter(has_text="GCD")).to_contain_text("Metadata settings")

    def saved_state():
        with closing(sqlite3.connect(db_path)) as db:
            return db.execute(
                "SELECT revision,snapshot_json FROM issue_metadata_baselines WHERE issue_id=37"
            ).fetchone()

    partial = saved_state()

    async def timed_out(self, endpoint, params=None):
        raise ComicVineError(504, "private transport detail", timed_out=True)

    monkeypatch.setattr(ComicVineProvider, "_request", timed_out)
    failure = refresh()
    assert failure.status == 409
    alert = links.get_by_role("alert")
    expect(alert).to_contain_text("ComicVine API: timed out")
    expect(alert).to_contain_text("GCD Local:")
    assert "private transport detail" not in failure.text()
    assert saved_state() == partial and legacy_snapshot(db_path, folder) == written

    monkeypatch.setattr(ComicVineProvider, "_request", updated)
    offline.rename(catalog)
    _priority_controls(page, url, catalog)
    page.goto(f"{url}/issues/37")
    result = refresh()
    assert result.ok and not any(o["source"] == "gcd_local" for o in result.json()["outcomes"])
    expect(links.get_by_role("status").filter(has_text="GCD")).to_have_count(0)
    assert legacy_snapshot(db_path, folder) == written
