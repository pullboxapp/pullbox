"""A v1.3 owner can extend a series and separately opt in to writing its sidecar."""

import json
import sqlite3
from contextlib import closing

import pytest
from playwright.sync_api import expect

from tests.api.test_gcd_local import gcd_dump
from tests.e2e.whats_new_upgrade import legacy_snapshot
from tests.e2e.whats_new_upgrade import seeded_server as seeded_server
from tests.e2e.whats_new_upgrade import upgraded_library as upgraded_library

pytestmark = pytest.mark.e2e


def _save_library_description(page, correction, *, synced=False):
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit series metadata")
    label = (
        "Managed series.json files will be updated."
        if synced
        else "series.json synchronization is off."
    )
    expect(dialog.get_by_text(label, exact=False)).to_be_visible()
    lock = dialog.get_by_role("button", name="Protect Description from refresh", exact=True)
    expect(lock).to_be_visible()
    if lock.get_attribute("aria-pressed") == "true":
        lock.click()
    if correction is not None:
        dialog.get_by_label("New Description", exact=True).fill(correction)
        lock.click()
    with page.expect_response("**/27/metadata-editor/write") as write:
        dialog.get_by_role("button", name="Save changes", exact=True).click()
    assert write.value.ok, write.value.text()
    expect(dialog.get_by_role("progressbar")).to_have_attribute(
        "aria-valuenow", "100", timeout=20000
    )
    dialog.get_by_role("button", name="Close", exact=True).click()


def test_upgrade_link_and_refresh_preserves_owned_file_and_edit(
    authed_page, upgraded_library, tmp_path
):
    page = authed_page
    url, (db_path, folder, original) = upgraded_library
    catalog_path = gcd_dump(tmp_path / "catalog.db")
    with closing(sqlite3.connect(catalog_path)) as catalog, catalog:
        catalog.execute(
            "UPDATE gcd_series SET name='Legacy Series', sort_name='Legacy Series', "
            "notes='Provider description' WHERE id=2999"
        )
        catalog.execute("UPDATE gcd_issue SET number='1' WHERE id IN (10,13)")

    def rows(sql):
        with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as db:
            return db.execute(sql).fetchall()

    page.goto(f"{url}/settings?tab=metadata")
    settings = page.get_by_test_id("gcd-local-access")
    settings.get_by_label("GCD SQLite database").fill(str(catalog_path))
    settings.get_by_role("button", name="Validate and enable GCD", exact=True).click()
    expect(settings.get_by_role("status")).to_contain_text("GCD is enabled")

    page.goto(f"{url}/series/27")
    correction = "My own series notes"
    _save_library_description(page, correction)
    assert rows("SELECT description FROM series WHERE id=27") == [(correction,)]
    page.goto(f"{url}/series/27")
    card = page.get_by_test_id("series-metadata-links")
    card.get_by_role("button", name="Link provider").click()
    dialog = page.get_by_role("dialog", name="Link metadata provider")
    dialog.locator("#series-link-source-trigger").click()
    page.get_by_role("option", name="GCD Local", exact=True).click()
    dialog.get_by_role("button", name="Search provider").click()
    dialog.get_by_role("button", name="Review Legacy Series").click()
    dialog.get_by_role("button", name="Link this series").click()
    expect(card).to_contain_text("GCD 2999")

    def refresh():
        with page.expect_response(lambda r: r.url.endswith("/series/27/refresh")) as result:
            page.get_by_test_id("series-action-refresh").click()
        return result.value

    blocked = refresh()
    assert blocked.status == 409, blocked.text()
    expect(page.get_by_text(blocked.json()["detail"], exact=True)).to_contain_text("Link provider")
    assert rows("SELECT id,status FROM issues WHERE series_id=27") == [(37, "OWNED")]
    assert legacy_snapshot(db_path, folder) == original

    page.goto(f"{url}/issues/37")
    card = page.get_by_test_id("issue-metadata-links")
    card.get_by_role("button", name="Link provider").click()
    dialog = page.get_by_role("dialog", name="Link issue metadata provider")
    with page.expect_response("**/37/metadata-links/candidates") as unavailable:
        dialog.get_by_role("button", name="Browse provider issues").click()
    assert unavailable.value.json()["status"] == "unconfigured"
    expect(dialog.get_by_role("alert")).to_contain_text(
        "ComicVine Local is not configured. Select GCD Local under Provider"
    )
    dialog.locator("#issue-link-source-trigger").click()
    page.get_by_role("option", name="GCD Local", exact=True).click()
    dialog.get_by_role("button", name="Browse provider issues").click()
    dialog.get_by_role("button", name="Review issue 1", exact=True).click()
    dialog.get_by_role("button", name="Link this issue").click()
    expect(card).to_contain_text("GCD 10")

    page.goto(f"{url}/series/27")
    previous = None
    for _ in range(2):
        with page.expect_navigation(wait_until="domcontentloaded"):
            result = refresh()
            assert result.ok, result.text()
        table = page.get_by_test_id("series-detail-issues-table")
        for designation in ("13B", "50-X"):
            expect(table).to_contain_text(designation)
        assert rows("SELECT issue_count,comicvine_id,description FROM series WHERE id=27") == [
            (3, 2727, correction)
        ]
        assert rows("SELECT COUNT(*) FROM issues WHERE series_id=27") == [(3,)]
        current = rows(
            "SELECT i.id,i.status,g.external_id FROM issues i "
            "JOIN issue_external_identities g ON g.issue_id=i.id "
            "WHERE i.series_id=27 AND g.identity_namespace='gcd' "
            "AND g.verification_state='verified' ORDER BY i.id"
        )
        assert current[0] == (37, "OWNED", "10")
        assert {row[1:] for row in current[1:]} == {("SKIPPED", "11"), ("SKIPPED", "12")}
        assert previous is None or previous == current
        previous = current
        assert legacy_snapshot(db_path, folder) == original

    _check_opted_in_sidecar(page, url, db_path, folder, original, refresh, correction)


def _check_opted_in_sidecar(page, url, db_path, folder, original, refresh, correction):
    page.goto(f"{url}/settings?tab=metadata")
    control = page.get_by_role("switch", name="Synchronize series.json")
    expect(control).not_to_be_checked()
    control.locator("..").click()
    with page.expect_response(
        lambda r: r.url.endswith("/api/v1/config") and r.request.method == "PUT"
    ) as saved:
        page.get_by_role("button", name="Save refresh settings").click()
    assert saved.value.ok, saved.value.text()
    assert legacy_snapshot(db_path, folder) == original

    page.goto(f"{url}/series/27")
    sidecar = folder / "series.json"
    published = None
    for scenario, updated, current in [("initial", 1, 0), ("repeat", 0, 1), ("edited", 0, 1)]:
        if scenario == "edited":
            correction = "An updated description for the next export"
            _save_library_description(page, correction, synced=True)
            edited = (sidecar.stat().st_ino, legacy_snapshot(db_path, folder)[1]["series.json"])
            assert edited != published
            assert (
                json.loads(sidecar.read_bytes())["pullbox"]["snapshot"]["values"]["description"]
                == correction
            )
        with page.expect_navigation(wait_until="domcontentloaded"):
            result = refresh()
            assert result.ok, result.text()
        assert json.loads(result.headers["x-pullbox-series-json-counts"]) == {
            "updated": updated,
            "current": current,
            "blocked": 0,
        }
        expect(page.get_by_text("series.json folders:", exact=False)).to_be_hidden()
        expect(page.get_by_role("button", name="Review series.json folders")).to_be_hidden()
        rows, files = legacy_snapshot(db_path, folder)
        assert rows == original[0]
        assert files.keys() == original[1].keys()
        assert files["Legacy Series 001.cbz"] == original[1]["Legacy Series 001.cbz"]
        signature = (sidecar.stat().st_ino, files["series.json"])
        document = json.loads(sidecar.read_bytes())
        assert document["custom"] == "keep this field"
        snapshot = document["pullbox"]["snapshot"]
        assert snapshot["values"]["description"] == correction
        assert snapshot["values"]["issue_count"] == 3
        assert {(r["namespace"], r["external_id"]) for r in snapshot["identities"]} == {
            ("comicvine", "2727"),
            ("gcd", "2999"),
        }
        if scenario == "repeat":
            assert signature == published
        elif scenario == "edited":
            assert signature == edited and signature != published
        published = signature
