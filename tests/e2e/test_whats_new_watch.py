"""Real Watch save/cancel and explicit completion, without replacing page content."""
# ruff: noqa: F811 - reuse the owning discovery/browser fixture.

import re
from datetime import UTC, date, datetime, timedelta
from threading import Event
from unittest.mock import AsyncMock

import pytest
from playwright.sync_api import expect
from sqlalchemy import delete, select

from pullbox.config import get_settings
from pullbox.database import get_session_factory
from pullbox.models.config import SystemConfig
from pullbox.models.direct_acquisition import DirectAcquisitionAttempt
from pullbox.models.download import DownloadHistory
from pullbox.models.library import LibraryRoot
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.series import Series
from pullbox.models.series_interest import SeriesInterest, SeriesInterestState
from pullbox.models.whats_new import WhatsNewCacheKind, WhatsNewReleaseCache
from pullbox.services.whats_new_refresh_queue import (
    WhatsNewRefreshCoordinator,
    run_whats_new_refresh,
)
from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.conftest import _run_async_blocking
from tests.e2e.test_whats_new_find_add import (
    release_page,  # noqa: F401
    remove_added_series,
)
from tests.e2e.test_whats_new_page import isolated_release_feed  # noqa: F401

pytestmark = pytest.mark.e2e


async def future_fixture():
    async with get_session_factory().begin() as session:
        await session.execute(delete(SeriesInterest))
        row = await session.scalar(select(WhatsNewReleaseCache))
        releases = [{**item, "store_date": "2099-01-01"} for item in row.payload["issues"]]
        row.store_date = date(2099, 1, 1)
        row.payload = {**row.payload, "store_date": "2099-01-01", "issues": releases}


@pytest.fixture
def watch_page(release_page):
    async def snapshot():
        async with get_session_factory()() as session:
            roots = (await session.scalars(select(LibraryRoot))).all()
            setting = await session.get(SystemConfig, "search_on_add_default")
            return {root.id: root.is_default_managed_destination for root in roots}, (
                setting.value if setting else None
            )

    defaults, add_setting = _run_async_blocking(snapshot())
    _run_async_blocking(future_fixture())
    yield release_page

    async def cleanup():
        async with get_session_factory().begin() as session:
            await session.execute(delete(SeriesInterest))
            for root_id, default in defaults.items():
                root = await session.get(LibraryRoot, root_id)
                if root:
                    root.is_default_managed_destination = default
            setting = await session.get(SystemConfig, "search_on_add_default")
            if add_setting is None and setting is not None:
                await session.delete(setting)
            elif setting is not None:
                setting.value = add_setting

    _run_async_blocking(cleanup())


@pytest.mark.parametrize("release_page", ["stable-default"], indirect=True)
def test_watch_reload_pull_list_cancel_and_rewatch(watch_page, seeded_server):
    page = watch_page
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(f"{seeded_server}/whats-new")
    table = page.get_by_test_id("whats-new-current-release-table")
    table.evaluate("el => { el.dataset.checkpoint = 'unchanged'; }")
    row = page.get_by_test_id("whats-new-release-row").filter(has_text="Atlas Deluxe")
    row.get_by_role("button", name="Watch", exact=True).click()
    expect(row).to_contain_text("Watching")
    expect(row.get_by_role("button", name="Cancel Watch", exact=True)).to_be_enabled()
    assert not errors
    expect(row.get_by_role("button", name="Cancel Watch", exact=True)).to_be_focused()
    expect(table).to_have_attribute("data-checkpoint", "unchanged")
    held = []
    page.route("**/api/v1/whats-new/watch/*/cancel", lambda route: held.append(route))
    cancel = row.get_by_role("button", name="Cancel Watch", exact=True)
    cancel.click()
    expect(cancel).to_be_disabled()
    assert len(held) == 1
    held.pop().continue_()
    expect(row.get_by_role("button", name="Watch", exact=True)).to_be_focused()
    page.unroute("**/api/v1/whats-new/watch/*/cancel")
    row.get_by_role("button", name="Watch", exact=True).click()
    expect(row.get_by_role("button", name="Cancel Watch", exact=True)).to_be_enabled()
    page.reload()
    expect(row).to_contain_text("Watching")
    page.goto(f"{seeded_server}/pull-list")
    section = page.get_by_test_id("pull-list-watching")
    expect(section).to_contain_text("Atlas Deluxe")
    expect(section).to_contain_text("Use Find & Add")
    watched = page.get_by_test_id("pull-list-watch-row").filter(has_text="Atlas Deluxe")
    watched.get_by_role("button", name="Cancel Watch", exact=True).click()
    expect(watched).not_to_be_visible()
    expect(section.get_by_role("heading", name="Watching", exact=True)).to_be_focused()
    page.reload()
    expect(
        page.get_by_test_id("pull-list-watch-row").filter(has_text="Atlas Deluxe")
    ).to_have_count(0)
    page.goto(f"{seeded_server}/whats-new")
    row.get_by_role("button", name="Watch", exact=True).click()
    expect(row).to_contain_text("Watching")


def test_cancel_watch_after_series_publication_returns_to_find_add(watch_page, seeded_server):
    page = watch_page
    page.goto(f"{seeded_server}/whats-new")
    row = page.get_by_test_id("whats-new-release-row").filter(has_text="Atlas Deluxe")
    row.get_by_role("button", name="Watch", exact=True).click()
    expect(row).to_contain_text("Watching")

    async def publish_series():
        async with get_session_factory().begin() as session:
            cached = await session.scalar(select(WhatsNewReleaseCache))
            observed = cached.fetched_at.astimezone(UTC).date()
            issues = [
                {
                    **release,
                    "series": {
                        **release["series"],
                        "publication_state": "published",
                        "publication_as_of": observed.isoformat(),
                    },
                }
                for release in cached.payload["issues"]
            ]
            cached.payload = {**cached.payload, "issues": issues}

    _run_async_blocking(publish_series())
    page.reload()
    row.get_by_role("button", name="Cancel Watch", exact=True).click()
    expect(row.get_by_role("button", name="Cancel Watch", exact=True)).to_have_count(0)
    expect(row.get_by_role("button", name="Watch", exact=True)).to_have_count(0)
    expect(row.get_by_test_id("whats-new-find-add")).to_be_focused()


async def publish_watched_fixture(*, publication_confirmed=False):
    factory = get_session_factory()
    async with factory.begin() as session:
        cached = await session.scalar(select(WhatsNewReleaseCache))
        releases = [
            {**release, "store_date": date.today().isoformat()}
            for release in cached.payload["issues"]
        ]
        if publication_confirmed:
            for release in releases:
                release["series"] = {
                    **release["series"],
                    "publication_state": "published",
                    "publication_as_of": datetime.now(UTC).date().isoformat(),
                }
        await session.execute(delete(WhatsNewReleaseCache))

    class Client:
        async def get_current_week(self):
            return {"store_date": date.today().isoformat(), "issues": releases}

        async def get_upcoming(self):
            return {"weeks": []}

    await run_whats_new_refresh(session_factory=factory, client=Client())
    async with factory() as session:
        assert (await session.scalar(select(SeriesInterest))).state is (
            SeriesInterestState.PROMOTED
            if publication_confirmed
            else SeriesInterestState.NEEDS_CONFIRMATION
        )


def test_refresh_moves_already_tracked_watch_out_of_pull_list(watch_page, seeded_server):
    page = watch_page
    page.goto(f"{seeded_server}/whats-new")
    row = page.get_by_test_id("whats-new-release-row").filter(has_text="Atlas Deluxe")
    row.get_by_role("button", name="Watch", exact=True).click()
    expect(row).to_contain_text("Watching")
    page.goto(f"{seeded_server}/pull-list")
    watched = page.get_by_test_id("pull-list-watch-row").filter(has_text="Atlas Deluxe")
    expect(watched).to_be_visible()

    async def add_verified_owner():
        async with get_session_factory().begin() as session:
            watch = await session.scalar(select(SeriesInterest))
            series = Series(
                title="Atlas Library Edition",
                sort_title="atlas library edition",
                monitored=True,
                preferred_library_root_id=watch.target_library_root_id,
            )
            session.add(series)
            await session.flush()
            session.add(
                SeriesExternalIdentity(
                    series_id=series.id,
                    identity_namespace="locg",
                    external_id=watch.source_series_id,
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
            return series.id

    async def remove_fixture(series_id):
        async with get_session_factory().begin() as session:
            await session.execute(delete(Series).where(Series.id == series_id))

    owner = _run_async_blocking(add_verified_owner())
    try:
        page.reload()
        expect(watched).to_contain_text("In library")
        expect(watched).to_contain_text("Atlas Library Edition")
        expect(watched.get_by_role("link", name="Open series")).to_have_attribute(
            "href", re.compile(rf"^/series/{owner}\?from=pull-list&return_to=")
        )
        expect(watched.get_by_role("button", name="Find & Add")).to_have_count(0)
        expect(watched.get_by_role("button", name="Cancel Watch")).to_be_enabled()
        _run_async_blocking(publish_watched_fixture(publication_confirmed=True))
        page.reload()
        expect(watched).to_have_count(0)
        page.goto(f"{seeded_server}/whats-new")
        expect(row).to_contain_text("Tracked")
        expect(row.get_by_test_id("whats-new-local-series")).to_have_attribute(
            "href", f"/series/{owner}"
        )
    finally:
        _run_async_blocking(remove_fixture(owner))


def test_refresh_now_adds_published_watched_series(
    watch_page, seeded_server, monkeypatch, tmp_path
):
    from pullbox.api.v1 import whats_new
    from pullbox.core.events import EventBus
    from pullbox.providers.metadata import sources
    from pullbox.services.catalog import reader as catalog_reader
    from pullbox.services.whats_new_data_client import WhatsNewDataClient
    from tests.unit.test_catalog_reader import installed_reader

    reader = installed_reader(tmp_path)
    monkeypatch.setattr(catalog_reader, "get_catalog_reader", lambda: reader)
    monkeypatch.setattr(sources, "get_catalog_reader", lambda: reader)
    page = watch_page
    page.goto(f"{seeded_server}/whats-new")
    row = page.get_by_test_id("whats-new-release-row").filter(has_text="Atlas Deluxe")
    row.get_by_role("button", name="Watch", exact=True).click()
    expect(row).to_contain_text("Watching")

    current_week = select(WhatsNewReleaseCache).where(
        WhatsNewReleaseCache.cache_kind == WhatsNewCacheKind.CURRENT_WEEK
    )

    async def saved_state():
        async with get_session_factory()() as session:
            watch = (await session.execute(select(SeriesInterest.__table__))).mappings().one()
            records = {}
            for model in (
                Series,
                SeriesExternalIdentity,
                DownloadHistory,
                DirectAcquisitionAttempt,
            ):
                records[model] = tuple(await session.scalars(select(model.id).order_by(model.id)))
            return dict(watch), records

    async def published_feed():
        async with get_session_factory().begin() as session:
            cached = await session.scalar(current_week)
            cached.cache_key = f"current-week:{cached.store_date.isoformat()}"
            cached.fetched_at = datetime.now(UTC) - timedelta(days=1)
            data = {**cached.payload, "issues": [dict(item) for item in cached.payload["issues"]]}
            release = next(
                item for item in data["issues"] if item["series"]["title"] == "Atlas Deluxe"
            )
            release["series"] = {
                **release["series"],
                "comicvine_series_id": 10,
                "publication_state": "published",
                "publication_as_of": datetime.now(UTC).date().isoformat(),
            }
            return data

    async def age_cache():
        async with get_session_factory().begin() as session:
            cached = await session.scalar(current_week)
            cached.fetched_at = datetime.now(UTC) - timedelta(days=1)

    feed = _run_async_blocking(published_feed())
    fetch_feed = AsyncMock(return_value=feed)
    monkeypatch.setattr(WhatsNewDataClient, "get_current_week", fetch_feed)
    monkeypatch.setattr(WhatsNewDataClient, "get_upcoming", AsyncMock(return_value={"weeks": []}))
    emitted = Event()
    added = []

    async def capture(_bus, event):
        added.append(event.series_id)
        emitted.set()

    monkeypatch.setattr(EventBus, "emit", capture)
    saved, records = _run_async_blocking(saved_state())
    try:
        completed = Event()

        async def observed_refresh():
            await run_whats_new_refresh()
            completed.set()

        with monkeypatch.context() as off:
            off.setenv("PULLBOX_METADATA_WHATS_NEW_ACTIONS_ENABLED", "false")
            get_settings.cache_clear()
            off.setattr(
                whats_new,
                "refresh_coordinator",
                WhatsNewRefreshCoordinator(runner=observed_refresh),
            )
            stale_cancel = page.request.post(
                f"{seeded_server}/api/v1/whats-new/watch/{saved['id']}/cancel",
                headers={"X-CSRF-Token": page.evaluate("readCsrfTokenFromBody()")},
            )
            assert stale_cancel.status == 404, stale_cancel.text()
            assert "not enabled" in stale_cancel.text()
            page.goto(f"{seeded_server}/pull-list")
            expect(page.get_by_test_id("pull-list-watching")).to_have_count(0)
            page.goto(f"{seeded_server}/whats-new")
            expect(row).to_be_visible()
            expect(page.get_by_role("columnheader", name="Library", exact=True)).to_have_count(0)
            expect(page.get_by_test_id("whats-new-find-add")).to_have_count(0)
            expect(page.get_by_test_id("whats-new-grab")).to_have_count(0)
            expect(row.get_by_role("button", name="Cancel Watch", exact=True)).to_have_count(0)
            page.get_by_test_id("whats-new-refresh-now").click()
            assert completed.wait(10), "read-only release refresh did not finish"
            fetch_feed.assert_awaited_once()
            assert not added
            assert _run_async_blocking(saved_state()) == (saved, records)
        get_settings.cache_clear()
        page.goto(f"{seeded_server}/pull-list")
        expect(
            page.get_by_test_id("pull-list-watch-row").filter(has_text="Atlas Deluxe")
        ).to_have_attribute("data-watch-id", str(saved["id"]))
        assert _run_async_blocking(saved_state()) == (saved, records)
        _run_async_blocking(age_cache())
        page.goto(f"{seeded_server}/whats-new")
        expect(row).to_be_visible()
        assert _run_async_blocking(saved_state()) == (saved, records)
        page.get_by_test_id("whats-new-refresh-now").click()
        assert emitted.wait(10), "refresh did not complete a normal Add"
        assert len(added) == 1
        page.reload()
        expect(row).to_contain_text("Tracked")
        expect(row.get_by_test_id("whats-new-local-series")).to_have_attribute(
            "href", f"/series/{added[0]}"
        )
        page.goto(f"{seeded_server}/pull-list")
        expect(
            page.get_by_test_id("pull-list-watch-row").filter(has_text="Atlas Deluxe")
        ).to_have_count(0)
    finally:
        get_settings.cache_clear()
        for series_id in added:
            path = page.request.get(f"{seeded_server}/api/v1/series/{series_id}").json()["path"]
            remove_added_series(page, seeded_server, series_id, path)


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 390), ("monitor", 320)])
def test_refresh_confirmation_has_actionable_release_link_and_cancel(
    watch_page, seeded_server, theme, width
):
    page = watch_page
    page.set_viewport_size({"width": width, "height": 900})
    page.emulate_media(reduced_motion="reduce")
    page.goto(f"{seeded_server}/whats-new")
    row = page.get_by_test_id("whats-new-release-row").filter(has_text="Atlas Deluxe")
    row.get_by_role("button", name="Watch", exact=True).click()
    expect(row.get_by_role("button", name="Cancel Watch", exact=True)).to_be_enabled()
    _run_async_blocking(publish_watched_fixture())
    page.reload()
    expect(row).to_contain_text("Needs confirmation")
    page.goto(f"{seeded_server}/pull-list")
    page.evaluate("theme => applyTheme(theme)", theme)
    watched = page.get_by_test_id("pull-list-watch-row").filter(has_text="Atlas Deluxe")
    expect(watched).to_contain_text("Needs confirmation")
    expect(watched).not_to_contain_text("Next release 2099")
    page.get_by_test_id("pull-list-series-link").first.hover()
    assert_no_axe_violations(page, name=f"watch-confirmation-{theme}-{width}")
    opener = watched.get_by_role("button", name="Find & Add", exact=True)
    opener.click(timeout=3500)
    finder = page.get_by_test_id("whats-new-find-dialog")
    expect(finder.get_by_label("Series title")).to_have_value("Atlas Deluxe")
    expect(page).to_have_url(f"{seeded_server}/pull-list")
    assert_no_axe_violations(
        page,
        name=f"watched-finder-{theme}-{width}",
        include=["[data-testid='whats-new-find-dialog']"],
    )
    finder.get_by_role("button", name="Cancel", exact=True).click()
    expect(opener).to_be_focused()
    watched.get_by_role("button", name="Cancel Watch", exact=True).click()
    expect(watched).not_to_be_visible()
    page.reload()
    expect(watched).not_to_be_visible()


@pytest.mark.parametrize(
    "entry,removed", [("pull-list", False), ("whats-new", True), ("whats-new", False)]
)
def test_watched_destination_problem_stops_search_and_offers_recovery(
    watch_page, seeded_server, tmp_path, entry, removed
):
    page = watch_page
    library = tmp_path / "shelf"
    library.mkdir()

    async def prepare():
        async with get_session_factory().begin() as session:
            root = LibraryRoot(name="Watch shelf", path=str(library), allow_managed_writes=True)
            session.add(root)
            await session.flush()
            release = await session.scalar(select(WhatsNewReleaseCache))
            release.fetched_at = release.last_successful_refresh_at = datetime.now(UTC)
            return root.id, release.id

    async def remove_root():
        async with get_session_factory().begin() as session:
            await session.execute(delete(LibraryRoot).where(LibraryRoot.id == root_id))

    root_id, cache_id = _run_async_blocking(prepare())
    try:
        page.goto(f"{seeded_server}/whats-new")
        data = page.request.get(
            f"{seeded_server}/api/v1/whats-new/resolve/{cache_id}/260001"
        ).json()
        assert data["watch_default_id"] and data["watch_default_id"] != root_id
        saved = page.request.post(
            f"{seeded_server}/api/v1/whats-new/watch",
            headers={"X-CSRF-Token": page.evaluate("readCsrfTokenFromBody()")},
            data={"selection": data["selection"], "library_root_id": root_id},
        )
        assert saved.ok, saved.text()
        if removed:
            _run_async_blocking(remove_root())
        else:
            library.rmdir()
        page.goto(f"{seeded_server}/{entry}")
        row = page.get_by_test_id(
            "whats-new-release-row" if entry == "whats-new" else "pull-list-watch-row"
        ).filter(has_text="Atlas Deluxe")
        opener = row.get_by_role("button", name="Find & Add", exact=True)
        searches = []
        page.on(
            "request",
            lambda r: searches.append(r.url) if "/whats-new/find-series/" in r.url else None,
        )
        opener.click()
        finder = page.get_by_test_id("whats-new-find-dialog")
        warning = finder.get_by_role("alert").filter(has_text="Watch")
        expect(warning).to_contain_text("removed" if removed else "Watch shelf")
        expect(finder.get_by_role("button", name="Search", exact=True)).not_to_be_visible()
        expect(finder.get_by_role("link", name="Open What's New")).not_to_be_visible()
        assert not searches
        recheck = finder.get_by_role("button", name="Recheck library")
        if removed:
            expect(recheck).not_to_be_visible()
            expect(warning).to_contain_text("Cancel Watch")
        else:
            expect(finder.get_by_role("link", name="Review library roots")).to_have_attribute(
                "href", "/settings?tab=media"
            )
            expect(recheck).to_be_focused()
            assert_no_axe_violations(
                page,
                name=f"watch-library-unavailable-{entry}",
                include=["[data-testid='whats-new-find-dialog']"],
            )
            library.mkdir()
            with page.expect_response(
                lambda r: r.url.endswith(
                    f"/watch/{saved.json()['id']}/resolve?expected_root_id={root_id}"
                )
            ) as retry:
                recheck.click()
            assert [r["id"] for r in retry.value.json()["roots"]] == [root_id]
            expect(finder.get_by_label("Series title")).to_have_value("Atlas Deluxe")
            expect(finder.get_by_role("button", name="Search", exact=True)).to_be_enabled()
            assert len(searches) == 1
        page.keyboard.press("Escape")
        expect(opener).to_be_focused()
        expect(row.get_by_role("button", name="Cancel Watch", exact=True)).to_be_enabled()
    finally:
        _run_async_blocking(remove_root())


def test_missing_watched_release_does_not_search_for_another_series(watch_page, seeded_server):
    page = watch_page
    page.goto(f"{seeded_server}/whats-new")
    row = page.get_by_test_id("whats-new-release-row").filter(has_text="Atlas Deluxe")
    row.get_by_role("button", name="Watch", exact=True).click()
    expect(row).to_contain_text("Watching")
    page.goto(f"{seeded_server}/pull-list")

    async def evict():
        async with get_session_factory().begin() as session:
            await session.execute(delete(WhatsNewReleaseCache))

    _run_async_blocking(evict())
    searches = []
    page.on(
        "request",
        lambda req: searches.append(req.url) if "/whats-new/find-series/" in req.url else None,
    )
    watched = page.get_by_test_id("pull-list-watch-row").filter(has_text="Atlas Deluxe")
    watched.get_by_role("button", name="Find & Add", exact=True).click()
    finder = page.get_by_test_id("whats-new-find-dialog")
    expect(finder).to_contain_text("No fresh release matches this Watch")
    expect(finder.get_by_role("link", name="Open What's New")).to_have_attribute(
        "href", "/whats-new"
    )
    expect(finder.get_by_role("button", name="Search", exact=True)).to_be_disabled()
    finder.get_by_role("button", name="Cancel", exact=True).click()
    expect(watched.get_by_role("button", name="Cancel Watch")).to_be_enabled()
    assert not searches
    page.reload()
    expect(watched).to_be_visible()
    watched.get_by_role("button", name="Find & Add", exact=True).click()
    finder.get_by_role("link", name="Open What's New").click()
    expect(page).to_have_url(f"{seeded_server}/whats-new")
    expect(page.get_by_test_id("whats-new-toolbar")).to_be_visible()
    expect(page.get_by_test_id("whats-new-empty-state")).to_be_visible()
    assert not searches


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 390), ("monitor", 320)])
def test_watching_controls_reflow_accessibility_and_cancel_focus(
    watch_page, seeded_server, theme, width, browser_name
):
    page = watch_page
    page.set_viewport_size({"width": width, "height": 900})
    page.emulate_media(reduced_motion="reduce")
    page.goto(f"{seeded_server}/whats-new")
    page.evaluate("theme => applyTheme(theme)", theme)
    row = page.get_by_test_id("whats-new-release-row").filter(has_text="Atlas Deluxe")
    row.get_by_role("button", name="Watch", exact=True).click()
    expect(row).to_contain_text("Watching")
    row.get_by_role("button", name="Cancel Watch", exact=True).click()
    expect(row.get_by_role("button", name="Watch", exact=True)).to_be_focused()
    row.get_by_role("button", name="Watch", exact=True).click()
    expect(row.get_by_role("button", name="Cancel Watch", exact=True)).to_be_enabled()
    page.goto(f"{seeded_server}/pull-list")
    expect(
        page.get_by_test_id("pull-list-watch-row").filter(has_text="Atlas Deluxe")
    ).to_be_visible()
    assert_no_axe_violations(page, name=f"watch-{theme}-{width}")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    page.screenshot(path=f"output/playwright/watch-{browser_name}-{theme}-{width}.png")


def test_watch_without_default_requires_library_choice_and_preserves_cancel_focus(
    watch_page, seeded_server
):
    async def unset_default():
        async with get_session_factory().begin() as session:
            roots = (await session.scalars(select(LibraryRoot))).all()
            root = next(root for root in roots if root.is_default_managed_destination)
            root.is_default_managed_destination = False
            return root.name

    root_name = _run_async_blocking(unset_default())
    page = watch_page
    page.goto(f"{seeded_server}/whats-new")
    row = page.get_by_test_id("whats-new-release-row").filter(has_text="Atlas Deluxe")
    trigger = row.get_by_role("button", name="Watch", exact=True)
    trigger.click()
    dialog = page.get_by_test_id("watch-root-dialog")
    expect(dialog).to_be_focused()
    expect(dialog.get_by_role("button", name="Watch", exact=True)).to_be_disabled()
    assert_no_axe_violations(page, name="watch-root", include=["[data-testid='watch-root-dialog']"])
    page.keyboard.press("Escape")
    expect(dialog).not_to_be_visible()
    expect(trigger).to_be_focused()
    trigger.click()
    dialog.get_by_label("Library destination").click()
    page.get_by_role("option").filter(has_text=root_name).click()
    dialog.get_by_role("button", name="Watch", exact=True).click()
    expect(dialog).not_to_be_visible()
    expect(row).to_contain_text("Watching")
    expect(row.get_by_role("button", name="Cancel Watch", exact=True)).to_be_focused()


@pytest.mark.parametrize("available", [False, True])
def test_real_watched_series_find_add_enables_monitoring_and_leaves_watch_list(
    watch_page, seeded_server, monkeypatch, tmp_path, request, available
):
    from pullbox.api.v1 import series as series_api
    from pullbox.providers.metadata import sources
    from pullbox.services.catalog import reader as catalog_reader
    from pullbox.services.provider_artwork import ProviderArtworkClient
    from tests.unit.test_catalog_reader import installed_reader

    reader = installed_reader(tmp_path)
    monkeypatch.setattr(catalog_reader, "get_catalog_reader", lambda: reader)
    monkeypatch.setattr(sources, "get_catalog_reader", lambda: reader)
    bus = AsyncMock()
    monkeypatch.setattr(series_api, "get_event_bus", lambda: bus)
    monkeypatch.setattr(ProviderArtworkClient, "download_cover", AsyncMock(return_value=False))

    async def pause_ordinary_add():
        async with get_session_factory().begin() as session:
            setting = await session.get(SystemConfig, "search_on_add_default")
            if setting is None:
                session.add(SystemConfig(key="search_on_add_default", value="false"))
            else:
                setting.value = "false"

    _run_async_blocking(pause_ordinary_add())
    page = watch_page
    page.goto(f"{seeded_server}/whats-new")
    row = page.get_by_test_id("whats-new-release-row").filter(has_text="Atlas Deluxe")
    row.get_by_role("button", name="Watch", exact=True).click()
    expect(row.get_by_role("button", name="Cancel Watch", exact=True)).to_be_enabled()
    if available:
        _run_async_blocking(publish_watched_fixture())
        page.goto(f"{seeded_server}/pull-list")
        watched = page.get_by_test_id("pull-list-watch-row").filter(has_text="Atlas Deluxe")
        expect(watched).to_contain_text("Needs confirmation")
        watched.get_by_role("button", name="Find & Add", exact=True).click()
    else:
        row.get_by_test_id("whats-new-find-add").click()
    finder = page.get_by_test_id("whats-new-find-dialog")
    query = finder.get_by_label("Series title")
    expect(query).to_have_value("Atlas Deluxe")
    query.fill("Dark Knight")
    with page.expect_response(
        lambda response: (
            "/whats-new/find-series/" in response.url and "q=Dark+Knight" in response.url
        )
    ) as searched:
        finder.get_by_role("button", name="Search", exact=True).click()
    assert searched.value.status == 200, searched.value.text()
    finder.locator("article").filter(has_text="Batman (2016)").get_by_role(
        "button", name="Select", exact=True
    ).click()
    dialog = page.get_by_test_id("add-series-dialog")
    with page.expect_response(
        lambda response: (
            response.url.endswith("/api/v1/series") and response.request.method == "POST"
        )
    ) as added:
        dialog.get_by_role("button", name="Add series", exact=True).click()
    response = added.value
    assert response.status == 201, response.text()
    record = response.json()

    def cleanup():
        remove_added_series(page, seeded_server, record["id"], record["path"])

    request.addfinalizer(cleanup)
    assert record["monitored"] is True and bus.emit.await_count == 1
    if available:
        expect(page).to_have_url(f"{seeded_server}/pull-list")
        expect(watched).to_have_count(0)
        expect(page.get_by_test_id(f"pull-list-row-{record['id']}")).to_be_visible()
        page.goto(f"{seeded_server}/whats-new")
    expect(row).to_contain_text("Tracked")
    page.reload()
    expect(row).to_contain_text("Tracked")
    expect(row.get_by_role("button", name="Cancel Watch", exact=True)).to_have_count(0)
    page.goto(f"{seeded_server}/pull-list")
    expect(
        page.get_by_test_id("pull-list-watch-row").filter(has_text="Atlas Deluxe")
    ).to_have_count(0)
