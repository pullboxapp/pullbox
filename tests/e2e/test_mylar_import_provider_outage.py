"""Register and roll back Mylar's recorded issue without writing the user's files."""

import sqlite3
import time
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest
from playwright.sync_api import expect

from scripts.mylar3_import_fixture import create_minimal_cbz, create_mylar3_db
from tests.e2e.test_local_import_provider_outage import import_with_review, rollback_import
from tests.e2e.test_local_import_provider_outage import offline_batman as offline_batman
from tests.e2e.test_series_link_cooldown import provider_clock as provider_clock
from tests.e2e.whats_new_upgrade import legacy_snapshot
from tests.e2e.whats_new_upgrade import seeded_server as seeded_server
from tests.e2e.whats_new_upgrade import upgraded_library as upgraded_library

pytestmark = pytest.mark.e2e


def source_snapshot(folder):
    snapshot = {}
    for path in folder.rglob("*"):
        if path.is_file():
            info = path.stat()
            snapshot[path.relative_to(folder)] = (
                sha256(path.read_bytes()).digest(),
                info.st_mtime_ns,
                info.st_mode,
                info.st_ino,
            )
    return snapshot


def test_mylar_recorded_issue_stays_in_place_during_outage_and_rollback(
    authed_page, upgraded_library, offline_batman, tmp_path, monkeypatch
):
    page = authed_page
    url, (database, old_folder, old_snapshot) = upgraded_library
    source = tmp_path / "mylar"
    comics = source / "comics"
    comic = comics / "unsorted" / "recorded.cbz"
    create_minimal_cbz(comic)
    mylar = source / "mylar.db"
    create_mylar3_db(
        mylar,
        series=[
            {
                "ComicID": "10",
                "ComicName": "Batman",
                "ComicYear": "2016",
                "ComicLocation": str(comic.parent),
                "Total": 1,
            }
        ],
        issues=[
            {
                "ComicID": "10",
                "IssueID": "100",
                "ComicName": "Batman",
                "Issue_Number": "0.5",
                "Location": comic.name,
            }
        ],
    )
    baseline = source_snapshot(source)
    root = page.request.post(
        url + "/api/v1/config/library-roots",
        headers={"X-CSRF-Token": page.evaluate("readCsrfTokenFromBody()")},
        data={
            "name": "Mylar originals",
            "path": str(comics),
            "allow_managed_writes": False,
            "allow_referenced_registrations": True,
        },
    )
    assert root.status == 201, root.text()
    series = offline_batman
    managed = Path(series["path"])
    managed_before = source_snapshot(managed)
    read_only = database.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(read_only, uri=True)) as db:
        target, previous = db.execute(
            "SELECT id,status FROM issues WHERE series_id=? AND comicvine_id=100", (series["id"],)
        ).fetchone()
        assert previous != "OWNED"

    job_id = import_with_review(page, url, mylar, monkeypatch, keep_in_place=True)
    results = page.get_by_test_id("import-collection-results")
    expect(results).to_contain_text("registered in their original locations")
    with closing(sqlite3.connect(read_only, uri=True)) as db:
        assert db.execute(
            """SELECT i.status,i.issue_number_text,f.file_path,f.library_root_id,f.storage_mode
               FROM issues i JOIN library_files f ON f.issue_id=i.id WHERE i.id=?""",
            (target,),
        ).fetchall() == [("OWNED", "0.5", str(comic), root.json()["id"], "referenced")]
        assert db.execute(
            """SELECT s.cv_match_method,f.matched_issue_id,f.status,
                      json_extract(f.diagnostics,'$.metadata_signals.comicvine_issue_id')
               FROM import_files f
               JOIN import_series s ON s.id=f.import_series_id WHERE f.import_job_id=?""",
            (job_id,),
        ).fetchall() == [("mylar3_cv_id", target, "IMPORTED", "mylar3")]
    assert source_snapshot(source) == baseline
    assert source_snapshot(managed) == managed_before
    history = page.context.new_page()
    try:
        history.goto(url + "/import?tab=history")
        history.get_by_test_id(f"import-history-rollback-{job_id}").click()
        dialog = history.get_by_role("dialog", name="Rollback import")
        expect(dialog).to_contain_text("Your original files stay in place")
        dialog.get_by_role("button", name="Cancel", exact=True).click()
        expect(dialog).to_be_hidden()
        with closing(sqlite3.connect(read_only, uri=True)) as db:
            assert db.execute(
                "SELECT status FROM import_jobs WHERE id=?", (job_id,)
            ).fetchone() == ("COMPLETED",)
            assert db.execute(
                "SELECT file_path FROM library_files WHERE issue_id=?", (target,)
            ).fetchall() == [(str(comic),)]
    finally:
        history.close()
    rollback_url = f"**/api/v1/import/{job_id}/rollback"

    def resume_after_rollback_finishes(route):
        # Reproduce a small rollback finishing before its response reaches the UI.
        response = route.fetch()
        assert response.ok, response.text()
        deadline = time.monotonic() + 10
        with closing(sqlite3.connect(read_only, uri=True)) as db:
            while time.monotonic() < deadline:
                if db.execute(
                    "SELECT status FROM import_jobs WHERE id=?", (job_id,)
                ).fetchone() == ("ROLLED_BACK",):
                    route.fulfill(response=response)
                    return
                time.sleep(0.01)
        raise AssertionError("Rollback did not finish before the resume navigation")

    page.route(rollback_url, resume_after_rollback_finishes)
    try:
        rollback_import(page, job_id, keep_in_place=True)
    finally:
        page.unroute(rollback_url, resume_after_rollback_finishes)
    page.goto(f"{url}/import?tab=collection&resume_job_id={job_id}&resume_step=4")
    expect(page.get_by_role("button", name="View import history", exact=True)).to_be_visible()
    with closing(sqlite3.connect(read_only, uri=True)) as db:
        assert db.execute("SELECT status FROM issues WHERE id=?", (target,)).fetchone() == (
            previous,
        )
        assert not db.execute("SELECT id FROM library_files WHERE issue_id=?", (target,)).fetchall()
    assert source_snapshot(source) == baseline
    assert source_snapshot(managed) == managed_before
    assert legacy_snapshot(database, old_folder) == old_snapshot
