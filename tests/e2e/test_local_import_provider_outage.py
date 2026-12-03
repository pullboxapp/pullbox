"""An unavailable online provider cannot stop a local catalog import."""

import asyncio
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Event
from zipfile import ZipFile

import httpx
import pytest
from playwright.sync_api import expect

from pullbox.providers.metadata import sources
from pullbox.providers.metadata.comicvine import ComicVineProvider
from pullbox.services.import_service import ImportService
from tests.e2e.conftest import _TEST_COVER_PNG
from tests.e2e.pages.import_page import ImportPage
from tests.e2e.test_metron_settings import TOKEN, save_metron
from tests.e2e.test_series_link_cooldown import provider_clock as provider_clock
from tests.e2e.whats_new_upgrade import legacy_snapshot
from tests.e2e.whats_new_upgrade import seeded_server as seeded_server
from tests.e2e.whats_new_upgrade import upgraded_library as upgraded_library
from tests.unit.test_catalog_reader import installed_reader
from tests.unit.test_metron_source import source

pytestmark = pytest.mark.e2e


def add_local_batman(page, url):
    page.goto(url + "/settings?tab=metadata")
    metron = page.get_by_test_id("metron-access")
    metron.get_by_label("Enable Metron").check()
    metron.get_by_label("Metron API token", exact=True).fill(TOKEN)
    save_metron(page)

    page.goto(url + "/series/add?q=Dark+Knight")
    notices = page.get_by_test_id("add-series-source-outcomes")
    expect(notices).to_contain_text("Metron: request timed out; try again in 300 seconds.")
    results = page.get_by_test_id("add-series-result-card")
    expect(results).to_have_count(1)
    trigger = results.get_by_role("button", name="Add", exact=True)
    expect(trigger).to_have_attribute("data-series-source", "comicvine_local")
    trigger.click()
    with page.expect_response("**/api/v1/series") as added:
        page.get_by_test_id("add-series-dialog").get_by_role(
            "button", name="Add series", exact=True
        ).click()
    assert added.value.status == 201, added.value.text()
    series = added.value.json()
    assert series["comicvine_id"] == 10
    return series


def source_comic(incoming):
    folder = incoming / "Batman (2016)"
    folder.mkdir(parents=True)
    comic = folder / "Batman 0.5.cbz"
    with ZipFile(comic, "w") as archive:
        archive.writestr("001.png", _TEST_COVER_PNG)
        archive.writestr("002.png", _TEST_COVER_PNG)
        archive.writestr(
            "ComicInfo.xml",
            "<ComicInfo><Series>Batman</Series><Number>0.5</Number><Year>2016</Year>"
            "<Notes>[cv_vol_id:10] [cv_issue_id:100]</Notes></ComicInfo>",
        )
    return comic


def import_with_review(page, url, incoming, monkeypatch, *, keep_in_place=False):
    wizard = ImportPage(page, url)
    wizard.goto()
    (wizard.source_mylar3_card if keep_in_place else wizard.source_filesystem_card).click()
    wizard.source_path_input.fill(str(incoming))
    (wizard.file_handling_in_place if keep_in_place else wizard.file_handling_managed).click()
    with page.expect_response("**/api/v1/import") as created:
        wizard.start_scan_button.click()
    assert created.value.ok, created.value.text()
    job_id = created.value.json()["id"]
    wizard.progress_continue_button.click(timeout=20000)
    wizard.click_review_control(wizard.review_matched_tab)
    selection = page.get_by_role("checkbox", name="Import ready files for Batman", exact=True)
    expect(selection).not_to_be_checked()
    selection.check()
    wizard.review_import_button.click()
    # Hold only the start so the browser can see both sides of the real worker's transition.
    release = Event()
    run_import = ImportService.run_import

    async def held_import(*args, **kwargs):
        assert await asyncio.to_thread(release.wait, 15)
        return await run_import(*args, **kwargs)

    monkeypatch.setattr(ImportService, "run_import", held_import)
    background = page.get_by_role("heading", name="Importing in the background")
    try:
        with page.expect_response(f"**/import/{job_id}/confirm") as confirmed:
            page.get_by_role("dialog", name="Ready to import").get_by_role(
                "button", name="Import ready files"
            ).click()
        assert confirmed.value.ok, confirmed.value.text()
        expect(background).to_be_visible()
        if keep_in_place:
            expect(
                page.get_by_test_id("import-background-notice").filter(visible=True)
            ).to_contain_text("registering your existing files")
    finally:
        release.set()
    expect(page.get_by_role("heading", name="Import complete", exact=True)).to_be_visible(
        timeout=20000
    )
    expect(background).to_be_hidden()
    page.get_by_role("button", name="Continue to results", exact=True).click(timeout=20000)
    expect(page.get_by_test_id("import-collection-results")).to_be_visible()
    return job_id


@pytest.fixture
def offline_batman(authed_page, upgraded_library, tmp_path, monkeypatch, provider_clock):
    url, (database, _, _) = upgraded_library
    reader = installed_reader(tmp_path)
    shutil.copytree(reader.root, database.parent / "data" / "catalog", dirs_exist_ok=True)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "UPDATE library_roots SET is_default_managed_destination=1, allow_managed_writes=1 WHERE id=1"
        )
    remote_queries = []
    cv_requests = []

    def unavailable(request):
        remote_queries.append((request.url.path, request.url.params.get("name")))
        raise httpx.ReadTimeout("offline fixture", request=request)

    async def unexpected_cv(*args, **kwargs):
        cv_requests.append(True)
        raise AssertionError("Local import must not require a ComicVine API request")

    monkeypatch.setattr(sources, "_metron", lambda _: source(unavailable))
    monkeypatch.setattr(ComicVineProvider, "_request", unexpected_cv)
    page = authed_page
    series = add_local_batman(page, url)
    yield series
    page.goto(url + "/series/add?q=Batman")
    notices = page.get_by_test_id("add-series-source-outcomes")
    expect(notices).to_contain_text("Metron: request timed out; try again in 300 seconds.")
    assert remote_queries == [("/api/series/", "Dark Knight")]
    assert not cv_requests


def rollback_import(page, job_id, *, keep_in_place=False):
    page.get_by_role("button", name="Rollback import", exact=True).click()
    dialog = page.get_by_role("dialog", name="Rollback import")
    expect(dialog).to_contain_text(
        "Your original files stay in place"
        if keep_in_place
        else "managed copies created by this import"
    )
    with page.expect_response(f"**/import/{job_id}/rollback") as rollback:
        dialog.get_by_role("button", name="Start rollback", exact=True).click()
    assert rollback.value.ok, rollback.value.text()
    expect(page.get_by_role("button", name="View import history", exact=True)).to_be_visible(
        timeout=20000
    )


def test_copy_comicvine_local_issue_while_metron_is_unavailable(
    authed_page, upgraded_library, tmp_path, monkeypatch, offline_batman
):
    url, (database, legacy_folder, legacy) = upgraded_library
    page = authed_page
    series = offline_batman
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
        target, previous_status = db.execute(
            "SELECT id,status FROM issues WHERE series_id=? AND comicvine_id=100", (series["id"],)
        ).fetchone()
        assert previous_status != "OWNED"
    incoming = tmp_path / "incoming"
    comic = source_comic(incoming)
    original = comic.read_bytes()
    job_id = import_with_review(page, url, incoming, monkeypatch)
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
        rows = db.execute(
            """SELECT i.comicvine_id, i.issue_number_text, i.status, f.file_path, f.library_root_id
               FROM issues i JOIN library_files f ON f.issue_id=i.id
               WHERE i.series_id=?""",
            (series["id"],),
        ).fetchall()
        assert len(rows) == 1
        issue_cv_id, number, status, path, root_id = rows[0]
        assert (issue_cv_id, number, status, root_id) == (100, "0.5", "OWNED", 1)
        assert db.execute(
            "SELECT status, matched_issue_id FROM import_files WHERE import_job_id=?", (job_id,)
        ).fetchall() == [("IMPORTED", target)]
    placed = Path(path).resolve(strict=True)
    assert placed.is_relative_to(Path(series["path"]).resolve(strict=True))
    assert not placed.samefile(comic)
    assert comic.read_bytes() == original
    with ZipFile(placed) as archive:
        assert archive.read("001.png") == archive.read("002.png") == _TEST_COVER_PNG

    rollback_import(page, job_id)
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
        assert db.execute("SELECT status FROM issues WHERE id=?", (target,)).fetchone() == (
            previous_status,
        )
        assert (
            db.execute("SELECT id FROM library_files WHERE issue_id=?", (target,)).fetchall() == []
        )
    assert not placed.exists()
    assert comic.read_bytes() == original
    assert legacy_snapshot(database, legacy_folder) == legacy
