"""One GCD note in the series editor, preview, and eligible on-disk sidecars."""

import json
import sqlite3
from contextlib import closing
from zipfile import ZipFile

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import _TEST_COVER_PNG
from tests.e2e.test_series_refresh_priority import _linked_catalogs, _priority_controls
from tests.e2e.whats_new_upgrade import seeded_server as seeded_server
from tests.e2e.whats_new_upgrade import upgraded_library as upgraded_library

pytestmark = pytest.mark.e2e


def _split_library(db_path, folder):
    original = folder / "Legacy Series 001.cbz"
    protected = [original]
    with closing(sqlite3.connect(db_path)) as db, db:
        for number, mode in enumerate(("managed", "referenced"), start=2):
            path = folder.parent / mode
            path.mkdir()
            comic = path / f"Legacy Series {number:03d}.cbz"
            with ZipFile(comic, "w") as archive:
                archive.writestr("001.png", _TEST_COVER_PNG)
                archive.writestr(
                    "ComicInfo.xml", f"<ComicInfo><Number>{number}</Number></ComicInfo>"
                )
            (path / "series.json").write_text(json.dumps({"custom": mode}))
            issue = db.execute(
                "INSERT INTO issues (series_id,issue_number,issue_number_text,status) "
                "VALUES (27,?,?,'OWNED')",
                (number, str(number)),
            ).lastrowid
            db.execute(
                "INSERT INTO issue_external_identities "
                "(issue_id,identity_namespace,external_id,verification_state,evidence_kind) "
                "VALUES (?,'gcd',?,'verified','user_selection')",
                (issue, str(9 + number)),
            )
            db.execute(
                """INSERT INTO library_files
                   (issue_id, library_root_id, file_name, file_path, file_size,
                    file_format, file_modified_at, match_confidence, has_comicinfo, storage_mode)
                   SELECT ?, library_root_id, ?, ?, ?, file_format,
                          file_modified_at, match_confidence, has_comicinfo, ?
                   FROM library_files WHERE id=47""",
                (issue, comic.name, str(comic), comic.stat().st_size, mode),
            )
            protected.append(comic)
            if mode == "referenced":
                protected.append(path / "series.json")
    return protected


def test_gcd_series_note_reaches_editor_and_only_managed_sidecars(
    authed_page, upgraded_library, tmp_path, monkeypatch
):
    page = authed_page
    url, (db_path, folder, _) = upgraded_library
    note = "Reader's R&D: <notes> and literal &amp;"
    catalog = _linked_catalogs(db_path, tmp_path, monkeypatch)
    with closing(sqlite3.connect(catalog)) as db, db:
        db.execute("UPDATE gcd_series SET notes=?,issue_count=3 WHERE id=2999", (note,))
        db.executemany("UPDATE gcd_issue SET number=?,deleted=0 WHERE id=?", [("2", 11), ("3", 12)])
    files = _split_library(db_path, folder)
    outputs = {
        folder / "series.json": "keep this field",
        folder.parent / "managed/series.json": "managed",
    }

    def contents(paths):
        return [(p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino) for p in paths]

    original, unchanged = contents(outputs), contents(files)
    _priority_controls(page, url, catalog)(True)
    page.goto(f"{url}/series/27")
    with page.expect_navigation(wait_until="domcontentloaded"):
        with page.expect_response("**/series/27/refresh") as refresh:
            page.get_by_test_id("series-action-refresh").click()
        assert refresh.value.ok, refresh.value.text()
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    editor = page.get_by_role("dialog", name="Edit series metadata")
    editor.get_by_role("button", name="All fields", exact=True).click()
    field = editor.get_by_role("group", name="Description", exact=True)
    expect(field.get_by_text(f"Library: {note}", exact=True)).to_be_visible()
    expect(field.get_by_text("Saved source: GCD Local", exact=True)).to_be_visible()
    editor.get_by_role("button", name="Close", exact=True).click()

    button = page.get_by_role("button", name="Write series metadata", exact=True)
    button.click()
    dialog = page.get_by_role("dialog", name="Write series metadata")
    expect(dialog.get_by_text("Files kept in place are not modified.", exact=False)).to_be_visible()
    dialog.get_by_text("Compiled metadata", exact=True).click()
    expect(dialog.locator("pre")).to_contain_text(note)
    assert contents(outputs) == original
    dialog.get_by_role("button", name="Write series.json", exact=True).click()
    expect(dialog.get_by_role("status")).to_contain_text("Wrote 2 series.json")
    for path, custom in outputs.items():
        sidecar = json.loads(path.read_bytes())
        assert sidecar["custom"] == custom
        snapshot = sidecar["pullbox"]["snapshot"]
        assert snapshot["values"]["description"] == note
        assert (
            next(o for o in snapshot["origins"] if o["field"] == "description")["source"]
            == "gcd_local"
        )
    published = contents(outputs)
    dialog.get_by_role("button", name="Close", exact=True).click()
    with page.expect_response("**/27/sidecar/preview") as repeated:
        button.click()
    assert sorted(t["action"] for t in repeated.value.json()["targets"]) == [
        "blocked",
        "unchanged",
        "unchanged",
    ]
    expect(dialog.get_by_role("button", name="Write series.json", exact=True)).to_be_disabled()
    dialog.get_by_role("button", name="Close", exact=True).click()
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    editor.get_by_label("Library only", exact=True).check()
    editor.get_by_role("button", name="All fields", exact=True).click()
    field.get_by_label("Update Description", exact=True).check()
    editor.get_by_role("button", name="Update preview", exact=True).click()
    expect(field.get_by_text(f"Proposed: {note}", exact=True)).to_be_visible()
    with page.expect_response("**/27/metadata-editor/write") as saved:
        editor.get_by_role("button", name="Apply selected changes", exact=True).click()
    assert saved.value.ok, saved.value.text()
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT description FROM series WHERE id=27").fetchone() == (note,)
    assert contents(outputs) == published
    assert contents(files) == unchanged
