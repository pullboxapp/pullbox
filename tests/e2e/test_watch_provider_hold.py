"""One provider's rate limit must not strand other published Watches."""

import sqlite3
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from playwright.sync_api import expect

from pullbox.core.events import EventBus
from pullbox.core.provider_cooldown import ProviderCooldown
from pullbox.providers.metadata import sources
from pullbox.services.catalog import reader as catalog_reader
from pullbox.services.whats_new_refresh_queue import run_whats_new_refresh
from tests.e2e.conftest import _run_async_blocking
from tests.e2e.test_metron_settings import TOKEN, save_metron
from tests.e2e.test_series_link_cooldown import provider_clock as provider_clock
from tests.e2e.test_whats_new_find_add import release_page as release_page
from tests.e2e.test_whats_new_page import _release_summary
from tests.e2e.whats_new_upgrade import legacy_snapshot
from tests.e2e.whats_new_upgrade import seeded_server as seeded_server
from tests.e2e.whats_new_upgrade import upgraded_library as upgraded_library
from tests.unit.test_catalog_reader import installed_reader
from tests.unit.test_metron_source import envelope, issue_row, series_row, source

pytestmark = pytest.mark.e2e


def test_refresh_keeps_throttled_watch_and_adds_unrelated_series(
    release_page, upgraded_library, monkeypatch, provider_clock, tmp_path
):
    page = release_page
    url, (database, legacy_folder, original) = upgraded_library
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "UPDATE library_roots SET is_default_managed_destination=1, allow_managed_writes=1 "
            "WHERE id=1"
        )
    reader = installed_reader(tmp_path)
    monkeypatch.setattr(catalog_reader, "get_catalog_reader", lambda: reader)
    monkeypatch.setattr(sources, "get_catalog_reader", lambda: reader)
    emit = AsyncMock()
    monkeypatch.setattr(EventBus, "emit", emit)
    calls = Counter()

    def upstream(request):
        path = request.url.path
        calls[path] += 1
        if path == "/api/series/8/" and calls[path] == 1:
            return httpx.Response(429, headers={"Retry-After": "60"}, text="private diagnostic")
        for n in (8, 9):
            if path == f"/api/series/{n}/":
                return httpx.Response(
                    200, json=dict(series_row(n), name=f"Fixture {n}", issue_count=1)
                )
            if path == f"/api/series/{n}/issue_list/":
                issue = issue_row(10 * n + 1, "1")
                return httpx.Response(
                    200, json=envelope([dict(issue, series={"id": n}, image=None)])
                )
        pytest.fail(f"Unexpected provider path: {path}")

    cooldown = ProviderCooldown()
    monkeypatch.setattr(sources, "_metron", lambda _: source(upstream, cooldown=cooldown))
    page.goto(f"{url}/settings?tab=metadata")
    settings = page.get_by_test_id("metron-access")
    settings.get_by_label("Enable Metron").check()
    settings.get_by_label("Metron API token", exact=True).fill(TOKEN)
    save_metron(page)

    def refresh(*, published):
        releases = []
        today = datetime.now(UTC).date().isoformat()
        for index, (title, key, native_id) in enumerate(
            [
                ("Fixture 8", "metron_series_id", 8),
                ("Batman", "comicvine_series_id", 10),
                ("Fixture 9", "metron_series_id", 9),
            ]
        ):
            release = _release_summary(
                locg_issue_id=4000 + index,
                series_id=2000 + index,
                display_title=f"{title} #1",
                series_title=title,
                publisher_name="Test Press",
                publisher_id=501,
                issue_number="1",
                price=1.0,
            )
            release["store_date"] = today if published else "2099-01-01"
            if published:
                release["series"].update(
                    {key: native_id, "publication_state": "published", "publication_as_of": today}
                )
            releases.append(release)
        feed = AsyncMock()
        feed.get_current_week.return_value = {
            "store_date": today,
            "count": len(releases) if published else 0,
            "issues": releases if published else [],
        }
        feed.get_upcoming.return_value = {
            "weeks": []
            if published
            else [{"store_date": "2099-01-01", "count": len(releases), "issues": releases}]
        }
        _run_async_blocking(run_whats_new_refresh(client=feed))
        page.goto(f"{url}/whats-new?window={'current' if published else 'upcoming'}")

    def saved():
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
            return db.execute(
                "SELECT s.title, s.path, i.id FROM series s LEFT JOIN issues i ON i.series_id=s.id "
                "WHERE s.id != 27 ORDER BY s.title"
            ).fetchall()

    rows = page.get_by_test_id("whats-new-release-row")
    held, healthy = (rows.filter(has_text=title) for title in ["Fixture 8", "Batman #1"])
    manual = rows.filter(has_text="Fixture 9").get_by_role("button", name="Add Series", exact=True)
    refresh(published=False)
    for row in (held, healthy):
        row.get_by_role("button", name="Watch", exact=True).click()
        expect(row.get_by_text("Watching", exact=True)).to_be_visible()
    assert not saved() and not calls

    for seconds in (0, 59):
        provider_clock.elapsed = seconds
        refresh(published=True)
        expect(held.get_by_text("Watching", exact=True)).to_be_visible()
        expect(healthy.get_by_text("Tracked", exact=True)).to_be_visible()
        assert [row[0] for row in saved()] == ["Batman"]
        with page.expect_response("**/api/v1/whats-new/add-series") as refused:
            manual.click()
        assert refused.value.status == 409 and "private diagnostic" not in refused.value.text()
        remaining = "60 seconds" if seconds == 0 else "1 second"
        expect(
            page.get_by_text(f"Metron: requests paused; try again in {remaining}.", exact=False)
        ).to_be_visible()
        expect(manual).to_be_enabled()
        assert calls == {"/api/series/8/": 1} and emit.await_count == 1
        page.goto(f"{url}/pull-list")
        watches = page.get_by_test_id("pull-list-watch-row")
        expect(watches).to_have_count(1)
        expect(watches).to_contain_text("Fixture 8")

    provider_clock.elapsed = 61
    refresh(published=True)
    expect(held.get_by_text("Tracked", exact=True)).to_be_visible()
    expect(healthy.get_by_text("Tracked", exact=True)).to_be_visible()
    result = saved()
    assert [row[0] for row in result] == ["Batman", "Fixture 8"]
    assert all(Path(path).is_dir() and issue_id is not None for _, path, issue_id in result)
    assert calls == {"/api/series/8/": 2, "/api/series/8/issue_list/": 1}
    before = calls.copy()
    refresh(published=True)
    assert saved() == result and calls == before and emit.await_count == 2
    page.goto(f"{url}/pull-list")
    expect(page.get_by_test_id("pull-list-watch-row")).to_have_count(0)
    page.goto(f"{url}/whats-new")
    with page.expect_response("**/api/v1/whats-new/add-series") as added:
        manual.click()
    assert added.value.ok, added.value.text()
    assert [row[0] for row in saved()] == ["Batman", "Fixture 8", "Fixture 9"]
    assert legacy_snapshot(database, legacy_folder) == original
