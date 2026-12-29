"""Discovery is an inline explicit choice, with the normal verified Add preview."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from playwright.sync_api import expect

import pullbox
from pullbox.config import PullboxSettings, get_settings
from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.conftest import _run_async_blocking
from tests.e2e.test_source_series_add import preview
from tests.e2e.test_whats_new_page import _release_summary, _seed_whats_new_current_week
from tests.e2e.whats_new_upgrade import legacy_snapshot
from tests.e2e.whats_new_upgrade import seeded_server as seeded_server
from tests.e2e.whats_new_upgrade import upgraded_library as upgraded_library

pytestmark = pytest.mark.e2e


@pytest.fixture
def release_page(authed_page, seeded_server, monkeypatch, request):
    if getattr(request, "param", None) == "stable-default":
        monkeypatch.setattr(pullbox, "__version__", "2.0.0")
        monkeypatch.delenv("PULLBOX_METADATA_WHATS_NEW_ACTIONS_ENABLED", raising=False)
        monkeypatch.delenv("PULLBOX_METADATA_GCD_API_V2_ENABLED", raising=False)
        monkeypatch.setitem(PullboxSettings.model_config, "env_file", None)
    else:
        monkeypatch.setenv("PULLBOX_METADATA_WHATS_NEW_ACTIONS_ENABLED", "true")
    get_settings.cache_clear()
    _run_async_blocking(_seed_whats_new_current_week())
    yield authed_page
    get_settings.cache_clear()


def remove_added_series(page, server, series_id, folder=None):
    """Remove the disposable series through the records-only preview contract."""
    url = f"{server}/api/v1/series"
    page.wait_for_function("typeof readCsrfTokenFromBody === 'function'")
    headers = {"X-CSRF-Token": page.evaluate("readCsrfTokenFromBody()")}
    preview = page.request.post(
        f"{url}/delete-preview", data={"series_ids": [series_id]}, headers=headers
    )
    assert preview.ok, preview.text()
    headers["X-Deletion-Preview"] = preview.json()["tokens"]["records"]
    deleted = page.request.delete(f"{url}/{series_id}", headers=headers)
    assert deleted.status == 204, deleted.text()
    if folder:
        (Path(folder) / "series.json").unlink(missing_ok=True)
        Path(folder).rmdir()


def seed_legacy_week_with_missing_series():
    named = _release_summary(
        locg_issue_id=260001,
        display_title="Atlas Deluxe #1",
        series_title="Atlas Deluxe",
        series_id=960001,
        publisher_name="Zenith Press",
        publisher_id=501,
        price=4.99,
        issue_number="1",
    )
    sparse = {
        **named,
        "title": "Other edition #1",
        "display_title": "Other edition #1",
        "locg_issue_id": 260002,
        "locg_series_id": 960002,
        "series": None,
        "locg_url": "https://leagueofcomicgeeks.com/comic/260002/other-edition-1",
    }
    previous = {
        **named,
        "locg_issue_id": 260000,
        "title": "Atlas Deluxe #0",
        "display_title": "Atlas Deluxe #0",
        "issue_number": "0",
        "locg_url": "https://leagueofcomicgeeks.com/comic/260000/atlas-deluxe-0",
    }
    _run_async_blocking(_seed_whats_new_current_week([previous, named, sparse]))
    return sparse["locg_url"]


def install_responses(page, *, existing=False, active_watch_id=None, can_link=True):
    selection = {"cache_id": 1, "release_id": 260001, "fingerprint": "a" * 64}
    page.route(
        "**/api/v1/whats-new/resolve/**",
        lambda route: route.fulfill(
            json={
                "selection": selection,
                "title": "Atlas Deluxe",
                "publisher": "Zenith Press",
                "year": 2026,
                "can_link": can_link,
                "active_watch_id": active_watch_id,
                "locg_series_id": "960001" if can_link else None,
                "roots": [{"id": 1, "path": "/comics", "name": "Test"}],
            }
        ),
    )
    page.route(
        "**/whats-new/find-series/**",
        lambda route: route.fulfill(
            json={
                "search_results": [
                    {
                        "source": "metron_api",
                        "external_id": "42",
                        "title": "Verified series",
                        "year_start": 2024,
                        "publisher_name": "Test publisher",
                        "source_label": "Metron",
                        "issue_count": 12,
                        "cover_url": "",
                        "already_added": existing,
                        "library_series_id": 27 if existing else None,
                    }
                ],
                "search_source_messages": [],
                "search_error": None,
                "search_page": 1,
                "search_total_pages": 1,
                "search_total_results": 1,
                "search_source_options": [["all", "All enabled sources"], ["metron_api", "Metron"]],
            }
        ),
    )
    page.route("**/api/v1/metadata/series/preview", lambda route: route.fulfill(json=preview()))
    return selection


@pytest.mark.parametrize("can_link", [True, False], ids=["linked", "no-release-link"])
def test_explicit_inline_search_preview_add_preserves_release_table(
    release_page, seeded_server, can_link
):
    page = release_page
    selection = install_responses(page, can_link=can_link)
    adds = []

    def add(route):
        adds.append(route.request.post_data_json)
        assert route.request.headers.get("x-csrf-token")
        route.fulfill(json={"id": 91, "title": "Verified series", "monitored": True})

    page.route("**/api/v1/series", add)
    page.goto(f"{seeded_server}/whats-new")
    table = page.get_by_test_id("whats-new-current-release-table")
    table.evaluate("el => { el.dataset.checkpoint = 'unchanged'; }")
    trigger = page.get_by_test_id("whats-new-find-add").first
    trigger.click()
    picker = page.get_by_test_id("whats-new-find-dialog")
    expect(picker).to_be_visible()
    expect(picker.get_by_label("Series title")).to_have_value("Atlas Deluxe")
    expect(picker.get_by_role("button", name="Select", exact=True)).to_be_visible()
    assert not adds
    picker.get_by_role("button", name="Select", exact=True).click()
    preview_dialog = page.get_by_test_id("add-series-dialog")
    expect(preview_dialog.get_by_role("button", name="Add series", exact=True)).to_be_enabled()
    preview_dialog.get_by_role("button", name="Add series", exact=True).click()
    expect(preview_dialog).not_to_be_visible()
    assert adds == [
        {
            "source": "metron_api",
            "external_id": "42",
            "source_revision": 7,
            "library_root_id": 1,
            "whats_new_selection": selection,
        }
    ]
    expect(table).to_have_attribute("data-checkpoint", "unchanged")
    link = page.get_by_test_id("whats-new-local-series")
    if can_link:
        expect(link).to_have_attribute("href", "/series/91")
        expect(link).to_be_focused()
    else:
        expect(link).to_have_count(0)
        expect(trigger).to_be_focused()
    assert page.url == f"{seeded_server}/whats-new"


def test_sidebar_navigation_loads_inline_discovery_controller(release_page, seeded_server):
    page = release_page
    install_responses(page)
    page.goto(f"{seeded_server}/")
    page.get_by_role("link", name="What's New", exact=True).click()
    page.get_by_test_id("whats-new-find-add").first.click()
    picker = page.get_by_test_id("whats-new-find-dialog")
    expect(picker).to_be_visible()
    expect(picker.get_by_label("Series title")).to_have_value("Atlas Deluxe")
    expect(picker.get_by_role("button", name="Select", exact=True)).to_be_visible()


@pytest.mark.parametrize("can_link", [True, False])
def test_existing_watch_or_sparse_release_shows_the_actual_action(
    release_page, seeded_server, can_link
):
    page = release_page
    install_responses(
        page, existing=True, active_watch_id=5 if can_link else None, can_link=can_link
    )
    page.goto(f"{seeded_server}/whats-new")
    page.get_by_test_id("whats-new-find-add").first.click()
    finder = page.get_by_test_id("whats-new-find-dialog")
    if not can_link:
        expect(finder.get_by_role("link", name="View series")).to_have_attribute(
            "href", "/series/27"
        )
        expect(finder.get_by_role("button", name="Select", exact=True)).not_to_be_visible()
        return
    finder.get_by_role("button", name="Select", exact=True).click()
    dialog = page.get_by_test_id("add-series-dialog")
    expect(dialog.get_by_role("button", name="Link and track")).to_be_enabled()
    expect(dialog.get_by_text("Complete this Watch", exact=False)).to_be_visible()
    expect(dialog.get_by_text("Its monitoring setting", exact=False)).not_to_be_visible()


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 390), ("monitor", 320)])
def test_find_dialog_focus_reflow_and_accessibility(
    release_page, seeded_server, theme, width, browser_name
):
    page = release_page
    install_responses(page)
    page.set_viewport_size({"width": width, "height": 900})
    page.emulate_media(reduced_motion="reduce")
    page.goto(f"{seeded_server}/whats-new")
    page.evaluate("theme => applyTheme(theme)", theme)
    trigger = page.get_by_test_id("whats-new-find-add").first
    trigger.click()
    dialog = page.get_by_test_id("whats-new-find-dialog")
    expect(dialog.get_by_label("Series title")).to_be_focused()
    expect(dialog.get_by_role("button", name="Select", exact=True)).to_be_visible()
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    assert_no_axe_violations(
        page, name=f"find-add-{theme}-{width}", include=["[data-testid='whats-new-find-dialog']"]
    )
    dialog.screenshot(
        path=f"output/playwright/find-add-{browser_name}-{theme}-{width}.png", animations="disabled"
    )
    page.keyboard.press("Escape")
    expect(dialog).not_to_be_visible()
    expect(trigger).to_be_focused()


@pytest.fixture
def local_catalog(monkeypatch, tmp_path):
    from pullbox.api.v1 import series as series_api
    from pullbox.providers.metadata import sources
    from pullbox.services.catalog import reader as catalog_reader
    from pullbox.services.provider_artwork import ProviderArtworkClient
    from tests.unit.test_catalog_reader import installed_reader

    reader = installed_reader(tmp_path, legacy_series=True)
    monkeypatch.setattr(catalog_reader, "get_catalog_reader", lambda: reader)
    monkeypatch.setattr(sources, "get_catalog_reader", lambda: reader)
    bus = AsyncMock()
    monkeypatch.setattr(series_api, "get_event_bus", lambda: bus)
    monkeypatch.setattr(ProviderArtworkClient, "download_cover", AsyncMock(return_value=False))
    return bus


@pytest.mark.parametrize("release_page", ["stable-default"], indirect=True)
def test_real_local_find_preview_add_link_reload_and_paused_status(
    release_page, seeded_server, local_catalog, request, upgraded_library
):
    bus = local_catalog
    page = release_page
    db_path, folder, before_upgrade = upgraded_library[1]
    assert len(before_upgrade[0]) == 1
    assert legacy_snapshot(db_path, folder) == before_upgrade
    settings = get_settings()
    assert settings.metadata_whats_new_actions_enabled
    assert settings.metadata_gcd_api_v2_enabled
    assert not any(
        (
            settings.metadata_paired_import_writer_enabled,
            settings.metadata_paired_conversion_writer_enabled,
            settings.metadata_paired_download_writer_enabled,
            settings.metadata_paired_direct_writer_enabled,
        )
    )
    policy_url = f"{seeded_server}/api/v1/metadata/sources"
    policies = page.request.get(policy_url)
    assert policies.ok
    optional = {"metron_api", "gcd_local", "gcd_api_v2"}
    assert {row["source"] for row in policies.json() if not row["enabled"]} >= optional
    edition_url = seed_legacy_week_with_missing_series()
    page.goto(f"{seeded_server}/whats-new")
    rows = page.get_by_test_id("whats-new-release-row")
    expect(rows).to_have_count(3)
    partial = rows.filter(has_text="Other edition #1")
    expect(partial.get_by_role("link", name="Other edition #1")).to_have_attribute(
        "href", edition_url
    )
    expect(partial.get_by_role("button")).to_have_count(0)
    expect(partial).to_contain_text("Series details unavailable")
    row = rows.filter(has_text="Atlas Deluxe #1")
    row.get_by_role("button", name="Find & Add").press("Enter")
    finder = page.get_by_test_id("whats-new-find-dialog")
    recheck = finder.get_by_role("button", name="Recheck library")
    expect(recheck).to_be_focused()
    expect(finder.get_by_role("alert").filter(has_text="Make default")).to_be_visible()
    expect(finder.get_by_role("button", name="Search", exact=True)).not_to_be_visible()
    recheck.click()
    expect(recheck).to_be_focused()
    with page.expect_popup() as opened:
        finder.get_by_role("link", name="Review library roots").click()
    roots = opened.value
    make_default = roots.get_by_role("button", name="Make Library the default managed destination")
    make_default.click()
    expect(make_default).to_be_disabled()
    roots.close()

    def restore_root():
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("UPDATE library_roots SET is_default_managed_destination=0 WHERE id=1")

    request.addfinalizer(restore_root)
    recheck.click()
    query = finder.get_by_label("Series title")
    expect(query).to_have_value("Atlas Deluxe")
    query.fill("Dark Knight")
    with page.expect_response(
        lambda response: (
            "/whats-new/find-series/" in response.url and "q=Dark+Knight" in response.url
        )
    ) as searched:
        finder.get_by_role("button", name="Search", exact=True).click()
    search_response = searched.value
    assert search_response.status == 200, search_response.text()
    assert any(row["title"] == "Batman" for row in search_response.json()["search_results"])
    result = finder.locator("article").filter(has_text="Batman (2016)")
    expect(result.get_by_role("button", name="Select", exact=True)).to_be_enabled()
    result.get_by_role("button", name="Select", exact=True).click()
    dialog = page.get_by_test_id("add-series-dialog")
    add = dialog.get_by_role("button", name="Add series", exact=True)
    expect(add).to_be_enabled()
    create = dialog.get_by_role("checkbox", name="Create series.json in the new folder")
    expect(create).not_to_be_checked()
    create.check()
    with page.expect_response(
        lambda response: (
            response.url.endswith("/api/v1/series") and response.request.method == "POST"
        )
    ) as added:
        add.click()
    response = added.value
    assert response.status == 201, response.text()
    record = response.json()
    assert record["comicvine_id"] == 10
    assert Path(record["path"]).is_dir() and bus.emit.await_count == 1

    def cleanup():
        remove_added_series(page, seeded_server, record["id"], record["path"])

    request.addfinalizer(cleanup)
    sidecar = json.loads((Path(record["path"]) / "series.json").read_bytes())
    assert sidecar["pullbox"]["snapshot"]["values"]["title"] == "Batman"
    expect(
        rows.filter(has_text="Atlas Deluxe #0").get_by_test_id("whats-new-local-series")
    ).to_have_attribute("href", f"/series/{record['id']}")
    expect(row.get_by_test_id("whats-new-local-series")).to_be_focused()
    page.reload()
    expect(row.get_by_test_id("whats-new-local-series")).to_have_attribute(
        "href", f"/series/{record['id']}"
    )
    expect(row).to_contain_text("Tracked" if record["monitored"] else "Paused")
    tracked = page.request.put(
        f"{seeded_server}/api/v1/series/{record['id']}",
        data={"monitored": True},
        headers={"X-CSRF-Token": page.evaluate("readCsrfTokenFromBody()")},
    )
    assert tracked.status == 200
    page.reload()
    expect(row).to_contain_text("Tracked")
    update = page.request.put(
        f"{seeded_server}/api/v1/series/{record['id']}",
        data={"monitored": False},
        headers={"X-CSRF-Token": page.evaluate("readCsrfTokenFromBody()")},
    )
    assert update.status == 200
    page.reload()
    expect(row).to_contain_text("Paused")
    assert page.request.get(policy_url).json() == policies.json()
    assert legacy_snapshot(db_path, folder) == before_upgrade


def test_link_existing_upgraded_series_keeps_owned_file_and_pause(
    release_page, seeded_server, local_catalog, upgraded_library, request
):
    db_path, folder, baseline = upgraded_library[1]
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("UPDATE library_roots SET is_default_managed_destination=1 WHERE id=1")
        series_before = db.execute("SELECT id FROM series ORDER BY id").fetchall()

    def restore_root():
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("UPDATE library_roots SET is_default_managed_destination=0 WHERE id=1")

    request.addfinalizer(restore_root)
    page = release_page
    page.goto(f"{seeded_server}/whats-new")
    row = page.get_by_test_id("whats-new-release-row").filter(has_text="Budget Hero")
    row.get_by_role("button", name="Find & Add").click()
    finder = page.get_by_test_id("whats-new-find-dialog")
    expect(finder.get_by_label("Series title")).to_have_value("Budget Hero")
    finder.get_by_label("Series title").fill("Legacy Series")
    finder.get_by_role("button", name="Search", exact=True).click()
    result = finder.locator("article").filter(has_text="Legacy Series")
    expect(result).to_contain_text("In Library")
    result.get_by_role("button", name="Select", exact=True).click()
    dialog = page.get_by_test_id("add-series-dialog")
    link = dialog.get_by_role("button", name="Link release", exact=True)
    expect(link).to_be_enabled()
    expect(dialog.get_by_test_id("add-series-folder-preview")).not_to_be_visible()
    expect(dialog.get_by_role("checkbox")).not_to_be_visible()
    with page.expect_response(
        lambda resp: resp.url.endswith("/api/v1/series") and resp.request.method == "POST"
    ) as linked:
        link.click()
    assert linked.value.ok, linked.value.text()
    assert linked.value.request.post_data_json["whats_new_existing_link"] == {
        "series_id": 27,
        "watch_id": None,
    }
    page.reload()
    expect(row.get_by_test_id("whats-new-local-series")).to_have_attribute("href", "/series/27")
    expect(row).to_contain_text("Paused")
    assert legacy_snapshot(db_path, folder) == baseline
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT id FROM series ORDER BY id").fetchall() == series_before
    local_catalog.emit.assert_not_awaited()
