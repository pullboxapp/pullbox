"""A saved field follows core provider priority, not discovery or issue catalog order."""

import sqlite3
from contextlib import closing

import pytest
from playwright.sync_api import expect

from pullbox.core.encryption import encrypt_secret
from pullbox.providers.metadata.comicvine import ComicVineProvider
from tests.api.test_gcd_local import gcd_dump
from tests.e2e.test_upgraded_library_linked_catalog import _save_library_description
from tests.e2e.whats_new_upgrade import legacy_snapshot
from tests.e2e.whats_new_upgrade import seeded_server as seeded_server
from tests.e2e.whats_new_upgrade import upgraded_library as upgraded_library
from tests.unit.test_comicvine_source_reads import issue_payload, series_payload

pytestmark = pytest.mark.e2e


def _linked_catalogs(db_path, tmp_path, monkeypatch):
    catalog_path = gcd_dump(tmp_path / "catalog.db")
    with closing(sqlite3.connect(catalog_path)) as db, db:
        db.execute(
            "UPDATE gcd_series SET name='Legacy Series', sort_name='Legacy Series', "
            "notes='GCD series notes', issue_count=1 WHERE id=2999"
        )
        db.execute("UPDATE gcd_issue SET number='1' WHERE id=10")
        db.execute("UPDATE gcd_issue SET deleted=1 WHERE id IN (11,12,13)")
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "INSERT INTO system_config (key,value,value_type) VALUES ('comicvine_api_key',?,'string')",
            (encrypt_secret("browser-priority-fixture"),),
        )
        db.execute(
            "INSERT INTO series_external_identities "
            "(series_id,identity_namespace,external_id,verification_state,evidence_kind) "
            "VALUES (27,'gcd','2999','verified','user_selection')"
        )
        db.executemany(
            "INSERT INTO issue_external_identities "
            "(issue_id,identity_namespace,external_id,verification_state,evidence_kind) "
            "VALUES (37,?,?,'verified','user_selection')",
            [("gcd", "10"), ("comicvine", "272701")],
        )

    async def response(self, endpoint, params=None):
        if endpoint == "/volume/4050-2727/":
            return {
                "results": series_payload(
                    id=2727,
                    name="Legacy Series",
                    count_of_issues=1,
                    description="ComicVine series notes",
                )
            }
        if endpoint == "/issue/4000-272701/":
            return {
                "results": issue_payload(
                    272701,
                    volume={"id": 2727},
                    issue_number="1",
                    description="ComicVine issue notes",
                )
            }
        assert endpoint == "/issues/" and params["filter"] == "volume:2727"
        return {
            "number_of_total_results": 1,
            "results": [issue_payload(272701, volume={"id": 2727}, issue_number="1")],
        }

    monkeypatch.setattr(ComicVineProvider, "_request", response)
    return catalog_path


def _priority_controls(page, url, catalog):
    settings_url = f"{url}/settings?tab=metadata"
    page.goto(settings_url)
    gcd = page.get_by_test_id("gcd-local-access")
    gcd.get_by_label("GCD SQLite database").fill(str(catalog))
    gcd.get_by_role("button", name="Validate and enable GCD").click()
    expect(gcd.get_by_role("status")).to_contain_text("GCD is enabled")

    def change_priority(prefer_gcd):
        page.goto(settings_url)
        card = page.get_by_test_id("metadata-source-priority")
        card.get_by_text("Advanced domain priorities", exact=True).click()
        override = card.get_by_label("Use a separate order for Core metadata")
        if prefer_gcd:
            override.check()
            order = card.get_by_test_id("metadata-order-core")
            labels = order.locator("[data-source-label]")
            for _ in range(labels.all_text_contents().index("GCD Local Database")):
                order.get_by_role("button", name="Move GCD Local Database up", exact=True).click()
            expect(labels.first).to_have_text("GCD Local Database")
        else:
            override.uncheck()
        with page.expect_response("**/api/v1/metadata/priorities") as saved:
            card.get_by_role("button", name="Save metadata priority").click()
        assert saved.value.ok, saved.value.text()

    return change_priority


def test_series_refresh_uses_saved_core_priority(
    authed_page, upgraded_library, tmp_path, monkeypatch
):
    page = authed_page
    url, (db_path, folder, original) = upgraded_library
    catalog = _linked_catalogs(db_path, tmp_path, monkeypatch)
    change_priority = _priority_controls(page, url, catalog)

    def refresh_and_check(value, source):
        page.goto(f"{url}/series/27")
        with page.expect_navigation(wait_until="domcontentloaded"):
            with page.expect_response("**/series/27/refresh") as result:
                page.get_by_test_id("series-action-refresh").click()
            assert result.value.ok, result.value.text()
        page.get_by_role("button", name="Edit metadata", exact=True).click()
        editor = page.get_by_role("dialog", name="Edit series metadata")
        field = editor.get_by_role("group", name="Description", exact=True)
        expect(field.get_by_label("New Description", exact=True)).to_have_value(value)
        lock = field.get_by_role("button", name="Protect Description from refresh", exact=True)
        if source is None:
            expect(lock).to_have_attribute("aria-pressed", "true")
            expect(field.get_by_label("New Description", exact=True)).to_be_disabled()
            expect(field.get_by_text("Saved source: Custom", exact=True)).to_be_visible()
        else:
            expect(lock).to_have_attribute("aria-pressed", "false")
            expect(field.get_by_text(source, exact=True)).to_be_visible()
        editor.get_by_role("button", name="Close", exact=True).click()
        assert legacy_snapshot(db_path, folder) == original

    refresh_and_check("ComicVine series notes", "Saved source: ComicVine API")
    change_priority(True)
    refresh_and_check("GCD series notes", "Saved source: GCD Local")
    change_priority(False)
    refresh_and_check("ComicVine series notes", "Saved source: ComicVine API")
    _save_library_description(page, "My own series notes")
    change_priority(True)
    refresh_and_check("My own series notes", None)
    _save_library_description(page, None)
    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as db:
        assert db.execute("SELECT description FROM series WHERE id=27").fetchone() == (
            "My own series notes",
        )
    refresh_and_check("GCD series notes", "Saved source: GCD Local")
