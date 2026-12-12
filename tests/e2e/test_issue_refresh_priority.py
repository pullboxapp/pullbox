"""An explicit file write reflects the selected provider without altering comic pages."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from zipfile import ZipFile

import pytest
from defusedxml import ElementTree
from playwright.sync_api import expect

from tests.e2e.test_series_refresh_priority import _linked_catalogs, _priority_controls
from tests.e2e.whats_new_upgrade import legacy_snapshot
from tests.e2e.whats_new_upgrade import seeded_server as seeded_server
from tests.e2e.whats_new_upgrade import upgraded_library as upgraded_library

pytestmark = pytest.mark.e2e


def _linked_owned_issue(db_path, folder, tmp_path, monkeypatch):
    path = folder / "Legacy Series 001.cbz"
    catalog = _linked_catalogs(db_path, tmp_path, monkeypatch)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "UPDATE library_files SET file_modified_at=? WHERE id=47",
            (
                datetime.fromtimestamp(path.stat().st_mtime, UTC)
                .replace(tzinfo=None)
                .isoformat(" "),
            ),
        )
        db.execute("UPDATE issues SET comicvine_id=272701 WHERE id=37")
        assert (
            db.execute(
                "UPDATE series_external_identities SET verification_state='verified', "
                "evidence_kind='user_selection' WHERE series_id=27 AND identity_namespace='comicvine' "
                "AND external_id='2727'"
            ).rowcount
            == 1
        )
    return catalog, path


def test_refresh_then_explicit_paired_write(authed_page, upgraded_library, tmp_path, monkeypatch):
    page = authed_page
    url, (db_path, folder, original) = upgraded_library
    catalog, path = _linked_owned_issue(db_path, folder, tmp_path, monkeypatch)
    with ZipFile(path) as archive:
        original_pages = {n: archive.read(n) for n in archive.namelist() if not n.endswith(".xml")}
    notes = "Jack & Jill's printed <b>label</b> and literal &amp;."
    with closing(sqlite3.connect(catalog)) as db, db:
        db.execute("UPDATE gcd_issue SET notes=?, page_count=1 WHERE id=10", (notes,))
    change_priority = _priority_controls(page, url, catalog)
    page.goto(f"{url}/issues/37")
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT description FROM issues WHERE id=37").fetchone() == (None,)

    def refresh_and_check(value, source):
        page.goto(f"{url}/issues/37")
        links = page.get_by_test_id("issue-metadata-links")
        with page.expect_response("**/refresh-metadata") as refreshed:
            links.get_by_role("button", name="Refresh metadata").click()
        assert refreshed.value.ok, refreshed.value.text()
        description = page.get_by_test_id("issue-description-section")
        expect(description).to_contain_text(value)
        expect(description.locator("b")).to_have_count(0)
        links.get_by_text("Field Sources", exact=True).click()
        origin = links.get_by_role("row").filter(
            has=page.get_by_role("rowheader", name="Summary", exact=True)
        )
        expect(origin.get_by_role("cell")).to_have_text(source)
        page.get_by_role("button", name="Write file metadata", exact=True).click()
        with page.expect_response("**/metadata-editor/preview") as preview:
            page.get_by_role("button", name="Advanced fields", exact=True).click()
        assert preview.value.ok, preview.value.text()
        editor = page.get_by_role("dialog", name="Write file metadata")
        editor.get_by_role("button", name="All fields").click()
        field = editor.get_by_role("group", name="Summary", exact=True)
        expect(field.get_by_text(f"Saved source: {source}", exact=True)).to_be_visible()
        expect(field.get_by_text(f"Library: {value}", exact=True)).to_be_visible()
        editor.get_by_role("button", name="Close", exact=True).click()
        assert legacy_snapshot(db_path, folder) == original

    refresh_and_check("ComicVine issue notes", "ComicVine API")
    change_priority(True)
    refresh_and_check(notes, "GCD Local")
    page.get_by_role("button", name="Write file metadata", exact=True).click()
    writer = page.get_by_role("dialog", name="Write file metadata")
    write = writer.get_by_role("button", name="Write both metadata files")
    expect(write).to_be_enabled()
    assert legacy_snapshot(db_path, folder) == original
    write.click()
    expect(writer.get_by_text("Both metadata files are up to date.", exact=True)).to_be_visible(
        timeout=30000
    )
    with ZipFile(path) as archive:
        for name in ("ComicInfo.xml", "MetronInfo.xml"):
            xml = ElementTree.fromstring(archive.read(name))
            assert xml.findtext("Summary") == notes
            assert xml.findtext("Number") == "1"
        assert {
            n: archive.read(n) for n in archive.namelist() if not n.endswith(".xml")
        } == original_pages
    assert legacy_snapshot(db_path, folder)[1]["series.json"] == original[1]["series.json"]
    written = legacy_snapshot(db_path, folder)
    page.reload()
    with page.expect_response("**/file-metadata/preview") as preview:
        page.get_by_role("button", name="Write file metadata", exact=True).click()
    assert preview.value.ok, preview.value.text()
    assert preview.value.json()["unchanged"] and not preview.value.json()["conflicts"]
    assert legacy_snapshot(db_path, folder) == written
