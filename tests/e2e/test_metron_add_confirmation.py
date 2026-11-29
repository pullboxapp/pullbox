"""A throttled final Add must not lose the user's choices or create library data."""

import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import expect

from pullbox.core.provider_cooldown import ProviderCooldown
from pullbox.providers.metadata import sources
from tests.e2e.test_metron_settings import TOKEN, save_metron
from tests.e2e.test_series_link_cooldown import provider_clock as provider_clock
from tests.e2e.whats_new_upgrade import legacy_snapshot
from tests.e2e.whats_new_upgrade import seeded_server as seeded_server
from tests.e2e.whats_new_upgrade import upgraded_library as upgraded_library
from tests.unit.test_metron_source import envelope, issue_row, series_row, source

pytestmark = pytest.mark.e2e


def test_confirm_after_metron_hold_requires_a_fresh_preview_and_explicit_add(
    authed_page, upgraded_library, monkeypatch, provider_clock
):
    page = authed_page
    url, (database, folder, original) = upgraded_library
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "UPDATE library_roots SET is_default_managed_destination=1, allow_managed_writes=1 "
            "WHERE id=1"
        )
    rows = dict(series_row(8), name="Fixture 8", issue_count=1)
    member = dict(issue_row(81, "1"), image=None)
    calls = Counter()
    block_catalog = False

    def upstream(request):
        path = request.url.path
        calls[path] += 1
        if block_catalog and path == "/api/series/8/issue_list/":
            return httpx.Response(429, headers={"Retry-After": "60"}, text="private diagnostic")
        payload = {
            "/api/series/": envelope([rows]),
            "/api/series/8/": rows,
            "/api/series/8/issue_list/": envelope([member]),
        }[path]
        return httpx.Response(200, json=payload)

    def library_rows():
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
            return db.execute(
                "SELECT s.id, i.issue_number FROM series s LEFT JOIN issues i ON i.series_id = s.id "
                "WHERE s.title = 'Fixture 8'"
            ).fetchall()

    cooldown = ProviderCooldown()
    monkeypatch.setattr(sources, "_metron", lambda _: source(upstream, cooldown=cooldown))
    page.goto(f"{url}/settings?tab=metadata")
    settings = page.get_by_test_id("metron-access")
    settings.get_by_label("Enable Metron").check()
    settings.get_by_label("Metron API token", exact=True).fill(TOKEN)
    save_metron(page)
    page.goto(f"{url}/series/add?q=Fixture+8&source=metron_api")
    card = page.get_by_test_id("add-series-result-card")
    card.get_by_role("button", name="Add", exact=True).click()
    dialog = page.get_by_test_id("add-series-dialog")
    add = dialog.get_by_role("button", name="Add series", exact=True)
    retry = dialog.get_by_role("button", name="Retry preview", exact=True)
    sidecar = dialog.get_by_label("Create series.json in the new folder")
    expect(add).to_be_enabled()
    sidecar.check()
    dest = folder.parent / dialog.get_by_test_id("add-series-folder-preview").inner_text()
    block_catalog = True
    with page.expect_response("**/api/v1/series") as rejected:
        add.click()
    assert rejected.value.status == 409 and "private diagnostic" not in rejected.value.text()
    expect(dialog.get_by_role("alert")).to_have_text(
        "Metron: requests paused; try again in 60 seconds. Select Retry preview to continue."
    )
    expect(add).to_be_disabled()
    expect(sidecar).to_be_checked()
    assert library_rows() == [] and not dest.exists()
    before = calls.copy()

    block_catalog = False
    provider_clock.elapsed = 59
    retry.click()
    expect(dialog.get_by_role("alert")).to_contain_text("1 second.")
    expect(add).to_be_disabled()
    assert calls == before

    provider_clock.elapsed = 61
    retry.click()
    expect(add).to_be_enabled()
    expect(sidecar).to_be_checked()
    expect(dialog.get_by_role("heading")).to_contain_text("Fixture 8")
    assert calls["/api/series/8/issue_list/"] > before["/api/series/8/issue_list/"]
    assert library_rows() == [] and not dest.exists()
    with page.expect_response("**/api/v1/series") as confirmed:
        add.click()
    assert confirmed.value.status == 201, confirmed.value.text()
    record = confirmed.value.json()
    expect(page.get_by_test_id("add-series-existing-title-link")).to_have_attribute(
        "href", f"/series/{record['id']}"
    )
    assert library_rows() == [(record["id"], 1)]
    assert Path(record["path"]) == dest
    written = dest / "series.json"
    saved = written.read_bytes(), written.stat().st_mtime_ns
    replay = page.request.post(
        confirmed.value.url,
        data=confirmed.value.request.post_data_json,
        headers={"X-CSRF-Token": page.evaluate("readCsrfTokenFromBody()")},
    )
    assert replay.status == 201 and replay.json()["id"] == record["id"], replay.text()
    assert replay.headers["x-pullbox-series-json"] == "existing"
    assert library_rows() == [(record["id"], 1)]
    assert (written.read_bytes(), written.stat().st_mtime_ns) == saved
    assert legacy_snapshot(database, folder) == original
