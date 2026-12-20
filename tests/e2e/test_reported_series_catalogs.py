"""Exercise two reported catalog discrepancies through the library browser controls."""

import sqlite3
from contextlib import closing
from datetime import date, timedelta

import httpx
import pytest
from playwright.sync_api import expect

from pullbox.core.encryption import encrypt_secret
from pullbox.providers.metadata import sources
from pullbox.providers.metadata.comicvine import ComicVineProvider
from tests.e2e.pages.series_detail import background_refresh
from tests.e2e.test_metron_settings import TOKEN, save_metron
from tests.e2e.whats_new_upgrade import legacy_snapshot
from tests.e2e.whats_new_upgrade import seeded_server as seeded_server
from tests.e2e.whats_new_upgrade import upgraded_library as upgraded_library
from tests.unit.test_comicvine_source_reads import issue_payload, series_payload
from tests.unit.test_metron_source import envelope, issue_row, series_row, source

pytestmark = pytest.mark.e2e


def _rows(path, sql, params=()):
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        return db.execute(sql, params).fetchall()


def _metron(page, url, monkeypatch, title, *, identifier, count, summary, cv_id=None):
    profile = dict(
        series_row(identifier),
        series=title + " (2026)",
        year_began=2026,
        name=title,
        issue_count=summary,
        cv_id=cv_id,
        gcd_id=None,
    )
    issues = [
        dict(
            issue_row(identifier * 100 + n, str(n)),
            series={"id": identifier},
            image=None,
            title=f"{title} chapter {n}",
        )
        for n in range(1, count + 1)
    ]
    issues[-1]["store_date"] = (date.today() + timedelta(days=30)).isoformat()
    listing = envelope(issues)

    def handle(request):
        path = request.url.path
        if path == "/api/series/":
            assert request.url.params["name"] == title
            payload = envelope([profile])
        elif path == f"/api/series/{identifier}/":
            payload = profile
        elif path == f"/api/series/{identifier}/issue_list/":
            payload = listing
        else:
            issue = next(i for i in issues if path == f"/api/issue/{i['id']}/")
            n = int(issue["number"])
            payload = {**issue, "cv_id": 100 + n if cv_id and n <= 5 else None}
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(sources, "_metron", lambda _: source(handle))
    page.goto(f"{url}/settings?tab=metadata")
    card = page.get_by_test_id("metron-access")
    card.get_by_label("Enable Metron").check()
    card.get_by_label("Metron API token", exact=True).fill(TOKEN)
    save_metron(page)
    return listing


def test_stale_count_can_retry_incomplete_add_then_open_both_issues(
    authed_page, upgraded_library, monkeypatch
):
    page = authed_page
    url, (db_path, folder, _) = upgraded_library
    title = "The Doom Patrol"
    listing = _metron(page, url, monkeypatch, title, identifier=9, count=2, summary=1)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "UPDATE library_roots SET is_default_managed_destination=1,allow_managed_writes=1 WHERE id=1"
        )
    folders = set(folder.parent.iterdir())

    async def no_comicvine_results(self, endpoint, params=None):
        return {"number_of_total_results": 0, "results": []}

    monkeypatch.setattr(ComicVineProvider, "_request", no_comicvine_results)
    # The visible thumbnail reads the issue list before the Add dialog opens.
    listing["count"] = 3
    with page.expect_response("**/api/v1/metadata/series/issues"):
        page.goto(f"{url}/series/add?q=The+Doom+Patrol")
    page.locator('[data-add-series-trigger="true"][data-series-source="metron_api"]').click()
    dialog = page.get_by_test_id("add-series-dialog")
    button = dialog.get_by_role("button", name="Add series", exact=True)
    expect(dialog.get_by_role("alert")).to_be_visible()
    expect(button).to_be_disabled()
    expect(dialog.locator(".add-series-modal-subtitle")).not_to_contain_text("1 issue")
    listing["count"] = 2
    dialog.get_by_role("button", name="Retry preview").click()
    expect(dialog).to_contain_text("2 issues")
    expect(button).to_be_enabled()

    listing["count"] = 3  # The final read now omits a promised member.
    with page.expect_response("**/api/v1/series") as blocked:
        button.click()
    assert blocked.value.status == 409, blocked.value.text()
    expect(button).to_be_disabled()
    expect(dialog.locator(".add-series-modal-subtitle")).not_to_contain_text("2 issues")
    expect(dialog.get_by_role("alert")).to_be_visible()
    assert not _rows(db_path, "SELECT id FROM series WHERE title='The Doom Patrol'")
    assert set(folder.parent.iterdir()) == folders

    listing["count"] = 2
    dialog.get_by_role("button", name="Retry preview").click()
    with page.expect_response("**/api/v1/series") as added:
        button.click()
    assert added.value.status == 201, added.value.text()
    record = added.value.json()
    assert record["issue_count"] == 2
    page.get_by_test_id("add-series-existing-title-link").click()
    expect(page.get_by_test_id("series-detail-issues-summary")).to_contain_text("2 total")
    table = page.get_by_test_id("series-detail-issues-table")
    members = _rows(
        db_path, "SELECT id FROM issues WHERE series_id=? ORDER BY issue_number", (record["id"],)
    )
    assert len(members) == 2
    for n, (issue_id,) in enumerate(members, 1):
        table.get_by_role("link", name=f"{title} chapter {n}", exact=True).click()
        expect(page).to_have_url(f"{url}/issues/{issue_id}")
        page.go_back()


def test_verified_link_extends_five_to_seven_without_replacing_owned_issue(
    authed_page, upgraded_library, monkeypatch
):
    page = authed_page
    url, (db_path, folder, _) = upgraded_library
    title = "Barbara Gordon: Breakout"
    listing = _metron(page, url, monkeypatch, title, identifier=8, count=7, summary=7, cv_id=2727)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "INSERT INTO system_config (key,value,value_type) VALUES ('comicvine_api_key',?,'string')",
            (encrypt_secret("mock-catalog"),),
        )
        db.execute("UPDATE series SET title=?,issue_count=5 WHERE id=27", (title,))
        db.execute("UPDATE issues SET comicvine_id=101 WHERE id=37")
        db.executemany(
            "INSERT INTO issues (series_id,issue_number,comicvine_id,status) VALUES (27,?,?,'SKIPPED')",
            [(n, 100 + n) for n in range(2, 6)],
        )
        db.execute(
            "INSERT INTO issue_external_identities "
            "(issue_id,identity_namespace,external_id,verification_state,evidence_kind) "
            "SELECT id,'comicvine',CAST(comicvine_id AS TEXT),'verified','provider_result' FROM issues WHERE series_id=27"
        )
        db.execute(
            "INSERT INTO issue_reader_states (issue_id,user_id,last_page_index,page_count) "
            "SELECT 37,id,0,1 FROM users WHERE username='admin'"
        )

    calls = []

    async def comicvine(self, endpoint, params=None):
        calls.append(endpoint)
        if endpoint == "/volume/4050-2727/":
            return {"results": series_payload(id=2727, name=title, count_of_issues=5)}
        if endpoint.startswith("/issue/4000-"):
            key = int(endpoint.rstrip("/").split("-")[-1])
            assert 101 <= key <= 105
            return {"results": issue_payload(key, volume={"id": 2727}, issue_number=str(key - 100))}
        assert endpoint == "/issues/" and params["filter"] == "volume:2727"
        return {
            "number_of_total_results": 5,
            "results": [
                issue_payload(100 + n, volume={"id": 2727}, issue_number=str(n))
                for n in range(1, 6)
            ],
        }

    monkeypatch.setattr(ComicVineProvider, "_request", comicvine)
    snapshot = legacy_snapshot(db_path, folder)
    saved = "SELECT id,comicvine_id,status FROM issues WHERE series_id=27 ORDER BY issue_number"
    first_five = _rows(db_path, saved)
    page.goto(f"{url}/series/27")
    expect(page.get_by_test_id("series-detail-issues-summary")).to_contain_text("5 total")
    card = page.get_by_test_id("series-metadata-links")
    card.get_by_role("button", name="Link provider").click()
    dialog = page.get_by_role("dialog", name="Link metadata provider")
    dialog.locator("#series-link-source-trigger").click()
    page.get_by_role("option", name="Metron", exact=True).click()
    dialog.get_by_role("button", name="Search provider").click()
    dialog.get_by_role("button", name=f"Review {title}").click()
    dialog.get_by_role("button", name="Link this series").click()
    expect(card).to_contain_text("Metron 8")
    expect(card.get_by_test_id("series-sync-status")).to_have_attribute(
        "data-phase", "finished", timeout=30000
    )
    assert not calls
    linked = _rows(db_path, saved)
    assert len(linked) == 7 and linked[:5] == first_five

    previous = None
    for _ in range(2):
        calls.clear()
        run = background_refresh(page, 27)
        assert "/issues/" in calls, (calls, run)
        expect(page.get_by_test_id("series-detail-issues-summary")).to_contain_text("7 total")
        table = page.get_by_test_id("series-detail-issues-table")
        for n in (6, 7):
            expect(table.get_by_text(f"{title} chapter {n}", exact=True)).to_be_visible()
        current = _rows(db_path, saved)
        assert len(current) == 7 and current[:5] == first_five
        assert _rows(
            db_path, "SELECT store_date FROM issues WHERE series_id=27 AND issue_number=7"
        ) == [(listing["results"][-1]["store_date"],)]
        assert previous is None or previous == current
        previous = current
        assert _rows(
            db_path, "SELECT last_page_index,page_count FROM issue_reader_states WHERE issue_id=37"
        ) == [(0, 1)]
        assert legacy_snapshot(db_path, folder) == snapshot
