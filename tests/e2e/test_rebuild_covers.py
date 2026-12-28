"""Preview and repair a series with an exact, shared cover, entirely offline."""

import io
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from playwright.sync_api import expect

from pullbox.database import get_session_factory
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.services import cover_resolver, library_artwork
from tests.e2e.accessibility import assert_no_axe_violations

pytestmark = pytest.mark.e2e


@pytest.fixture
def linked_covers(seeded_server, monkeypatch, tmp_path, request, browser_name):
    monkeypatch.setattr("pullbox.core.metadata_proxy._locg_enabled", True)
    first = request.node.callspec.params.get("first")
    title = f"Legacy {first}" if first else "Artwork Monthly"
    offset = {None: 0, "series": 100, "issue": 200, "paused": 300, "disabled": 400, "retry": 500}[
        first
    ]
    # Multiple browsers can share the seeded server in the same test session.
    title = f"{title} {browser_name}"
    offset += {"chromium": 0, "firefox": 1000, "webkit": 2000}[browser_name]

    async def seed():
        factory = get_session_factory()
        async with factory.begin() as db:
            series = Series(
                title=title,
                sort_title=title.lower(),
                issue_count=1,
                metadata_source="locg",
            )
            db.add(series)
            await db.flush()
            issue = Issue(series_id=series.id, issue_number=1, metadata_source="locg")
            db.add(issue)
            await db.flush()
            attrs = dict(
                identity_namespace="locg",
                verification_state="verified",
                evidence_kind="user_selection",
            )
            db.add_all(
                [
                    SeriesExternalIdentity(
                        series_id=series.id, external_id=str(42 + offset), **attrs
                    ),
                    IssueExternalIdentity(issue_id=issue.id, external_id=str(51 + offset), **attrs),
                ]
            )
            return series.id, issue.id, library_artwork.active_queue(db.bind)

    sid, iid, worker = seeded_server.run_on_server(seed())
    buf = io.BytesIO()
    Image.new("RGB", (700, 1050), "blue").save(buf, "JPEG")
    fetch = AsyncMock(return_value=buf.getvalue())
    monkeypatch.setattr(worker, "locg", fetch)
    covers = AsyncMock(return_value=tmp_path)
    monkeypatch.setattr(cover_resolver, "resolve_covers_dir", covers)
    monkeypatch.setattr("pullbox.services.cover_cache_service.resolve_covers_dir", covers)
    return sid, iid, fetch, title, 51 + offset


@pytest.mark.parametrize("first", ["disabled"])
def test_disabled_locg_parks_without_polling(
    authed_page, seeded_server, linked_covers, monkeypatch, first
):
    sid, _, fetch, _, _ = linked_covers

    async def prepare():
        factory = get_session_factory()
        async with factory() as db:
            worker = library_artwork.active_queue(db.bind)
        plan = await worker.preview(sid)
        monkeypatch.setattr("pullbox.core.metadata_proxy._locg_enabled", False)
        await worker.enqueue(plan)

    seeded_server.run_on_server(prepare())
    page = authed_page
    page.goto(f"{seeded_server}/utilities/rebuild-cover-cache?series_id={sid}")
    status = page.get_by_role("status").filter(has_text="LOCG is disabled")
    expect(status).to_contain_text("2 waiting for LOCG")
    assert status.get_attribute("hx-get") is None
    expect(page.get_by_role("button", name="Cancel rebuild")).to_be_visible()
    fetch.assert_not_awaited()
    page.get_by_role("button", name="Cancel rebuild").click()
    expect(page.locator("#cover-rebuild").get_by_text("Cancelled", exact=True)).to_be_visible()


@pytest.fixture
def isolated_artwork_history(seeded_server):
    from sqlalchemy import delete

    from pullbox.models.provider_cache import MetadataProviderCacheEntry
    from pullbox.services.locg_budget import ArtworkLedger

    async def reset():
        async with get_session_factory().begin() as db:
            await db.execute(
                delete(MetadataProviderCacheEntry).filter_by(
                    provider_name="locg", cache_kind=ArtworkLedger.kind, cache_key="shared"
                )
            )

    seeded_server.run_on_server(reset())
    yield
    seeded_server.run_on_server(reset())


@pytest.mark.usefixtures("isolated_artwork_history")
@pytest.mark.parametrize("first", ["retry"])
def test_artwork_403_shows_a_live_retry_countdown(
    authed_page, seeded_server, linked_covers, monkeypatch, first
):
    from pullbox.api.v1 import locg_links
    from pullbox.providers.metadata.locg import LocgDiscovery
    from pullbox.services.locg_budget import ArtworkDeferredError
    from pullbox.services.locg_cache import LocgStore

    sid, _, fetch, title, _ = linked_covers

    async def prepare():
        store = LocgStore(get_session_factory())
        started = await store.artwork.reserve(full=True, check_route=lambda: None)
        usage = await store.artwork.finish(started, 403, pause=0, valid=False)
        return store, usage.paused_until

    store, until = seeded_server.run_on_server(prepare())
    discovery = LocgDiscovery(AsyncMock(), store=store)
    monkeypatch.setattr(locg_links, "configured_discovery", lambda request: discovery)
    fetch.side_effect = ArtworkDeferredError("artwork_403", until)
    page = authed_page
    page.goto(
        f"{seeded_server}/utilities/rebuild-cover-cache?series_id={sid}&online=true&include_skipped=true"
    )
    page.get_by_role("button", name="Rebuild 2 covers").click()
    expect(page.get_by_text("2 waiting for LOCG", exact=True)).to_be_visible()
    page.get_by_test_id("header-activity").locator(":scope > button").click()
    entry = page.get_by_test_id("header-activity-operation").filter(has_text=title)
    expect(entry).to_contain_text("HTTP 403")
    timer = entry.get_by_text("Retrying in")
    expect(timer).to_be_visible()
    expect(timer).not_to_have_text(timer.inner_text())
    expect(entry).not_to_contain_text("Resume artwork")
    page.keyboard.press("Escape")
    page.get_by_role("button", name="Cancel rebuild").click()
    expect(page.locator("#cover-rebuild").get_by_text("Cancelled", exact=True)).to_be_visible()
    page.goto(f"{seeded_server}/settings?tab=metadata")
    card = page.get_by_test_id("locg-diagnostics")
    expect(card).to_contain_text("Artwork cooldown ends")
    expect(card.get_by_role("button", name="Resume artwork")).to_have_count(0)


@pytest.mark.usefixtures("isolated_artwork_history")
@pytest.mark.parametrize("first", ["paused"])
def test_paused_cover_job_and_separate_usage(
    authed_page, seeded_server, linked_covers, monkeypatch, first
):
    from pullbox.api.v1 import locg_links
    from pullbox.core import metadata_proxy
    from pullbox.providers.metadata.locg import LocgDiscovery
    from pullbox.services.locg_budget import ArtworkDeferredError
    from pullbox.services.locg_cache import LocgStore

    sid, _, fetch, title, _ = linked_covers
    monkeypatch.setattr(
        metadata_proxy,
        "_active",
        metadata_proxy.ProxySettings(enabled=True, host="proxy.test", locg=True),
    )

    now = datetime.now(UTC)

    async def prepare():
        store = LocgStore(get_session_factory(), now=lambda: now)
        await store.artwork.hit()
        started = await store.artwork.reserve(full=True, check_route=metadata_proxy.locg_proxy)
        await store.artwork.finish(started, 401, pause=300, valid=False)
        return store

    store = seeded_server.run_on_server(prepare())
    reader = AsyncMock()
    discovery = LocgDiscovery(reader, store=store)
    monkeypatch.setattr(locg_links, "configured_discovery", lambda request: discovery)
    fetch.side_effect = ArtworkDeferredError("access")
    page = authed_page
    page.goto(
        f"{seeded_server}/utilities/rebuild-cover-cache?series_id={sid}&online=true&include_skipped=true"
    )
    page.get_by_role("button", name="Rebuild 2 covers").click()
    expect(page.get_by_text("2 waiting for LOCG", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Cancel rebuild")).to_be_visible()
    page.get_by_test_id("header-activity").locator(":scope > button").click()
    entry = page.get_by_test_id("header-activity-operation").filter(has_text=title)
    expect(entry).to_contain_text("Artwork synchronization")
    expect(entry).to_contain_text("0 of 2 images processed")
    expect(entry).to_contain_text("Resume artwork")
    expect(entry.get_by_role("link", name="View")).to_have_attribute(
        "href", f"/utilities/rebuild-cover-cache?series_id={sid}"
    )
    entry.get_by_role("button", name="Pause", exact=True).click()
    expect(entry.get_by_role("button", name="Resume", exact=True)).to_be_visible()
    page.goto(f"{seeded_server}/utilities?tab=queue")
    job = page.get_by_test_id("utilities-queue-active-job").filter(has_text=title)
    job.get_by_role("button", name="Resume job").click()
    expect(job.get_by_role("button", name="Pause job")).to_be_visible()
    expect(job).to_contain_text("Resume artwork")
    assert seeded_server.run_on_server(store.artwork.diagnostics()).hold
    page.goto(f"{seeded_server}/utilities/rebuild-cover-cache?series_id={sid}")
    page.get_by_role("link", name="LOCG settings").click()
    card = page.get_by_test_id("locg-diagnostics")
    expect(card).to_contain_text("0 of 120")
    expect(card).to_contain_text("1 full-size")
    expect(card).to_contain_text("1 thumbnail cache hit")
    expect(card).to_contain_text("HTTP 401")
    expect(card).to_contain_text("at least 5 seconds apart")
    expect(card).to_contain_text("Artwork access needs confirmation after HTTP 401")
    expect(card).to_contain_text("Earliest retry after confirmation:")
    expect(card.get_by_test_id("locg-artwork")).not_to_contain_text("Artwork cooldown ends")
    expect(card.get_by_role("button", name="Resume LOCG", exact=True)).to_have_count(0)
    resume = card.get_by_role("button", name="Resume artwork")
    expect(resume).to_be_disabled()
    card.get_by_role("checkbox", name="I confirmed artwork access is restored").check()
    assert_no_axe_violations(
        page, name="locg-artwork", include=["[data-testid='locg-diagnostics']"]
    )
    now += timedelta(minutes=5)
    page.reload()
    expect(card).to_contain_text("Artwork access needs confirmation after HTTP 401")
    expect(card).not_to_contain_text("Earliest retry after confirmation:")
    expect(resume).to_be_disabled()
    card.get_by_role("checkbox", name="I confirmed artwork access is restored").check()
    fetch.side_effect = None
    resume.click()
    expect(card.get_by_text("Artwork access confirmed", exact=False)).to_be_visible()
    assert not seeded_server.run_on_server(store.artwork.diagnostics()).hold
    page.goto(f"{seeded_server}/utilities/rebuild-cover-cache?series_id={sid}")
    expect(page.get_by_text("2 saved", exact=True)).to_be_visible(timeout=10000)
    page.goto(f"{seeded_server}/utilities?tab=history")
    history = page.get_by_test_id("utilities-history-table")
    row = history.get_by_role("row").filter(has_text=f"Sync artwork: {title}")
    expect(row).to_contain_text("2 saved, 0 skipped")
    expect(row.get_by_role("link", name=f"Sync artwork: {title}")).to_have_attribute(
        "href", f"/utilities/rebuild-cover-cache?series_id={sid}"
    )
    assert not reader.mock_calls


@pytest.mark.parametrize("first", ["series", "issue"])
def test_enlarge_upgrades_legacy_thumbnail_only_on_click(
    authed_page, seeded_server, linked_covers, tmp_path, first
):
    sid, iid, fetch, _, external_id = linked_covers

    async def mark_thumbnail():
        async with get_session_factory().begin() as db:
            (await db.get(Series, sid)).cover_path = f"/api/v1/series/{sid}/cover"

    seeded_server.run_on_server(mark_thumbnail())
    folder = tmp_path / str(sid)
    folder.mkdir()
    Image.new("RGB", (156, 240), "green").save(folder / "series.jpg")
    page = authed_page
    pages = [(f"series/{sid}", "series"), (f"issues/{iid}", "issue")]
    if first == "issue":
        pages.reverse()
    for index, (url, scope) in enumerate(pages * 2):
        page.goto(f"{seeded_server}/{url}")
        image = page.get_by_test_id(f"{scope}-detail-cover-link")
        expect(image).to_be_visible(timeout=3000)
        page.wait_for_function(
            "selector => document.querySelector(selector).naturalWidth > 0",
            arg=f'[data-testid="{scope}-detail-cover-link"]',
        )
        if index == 0:
            assert image.evaluate("el => el.naturalWidth") == 156
            fetch.assert_not_called()
        image.click()
        page.wait_for_function(
            "document.querySelector('img[alt=\"Cover art\"]').naturalWidth === 700",
            timeout=5000,
        )
    fetch.assert_awaited_once_with(external_id)
    for name in ["series.jpg", "issue_001.jpg"]:
        with Image.open(folder / name) as saved:
            assert saved.size == (700, 1050)


def test_preview_rebuild_and_enlarge_local_cover(authed_page, seeded_server, linked_covers):
    sid, iid, fetch, title, external_id = linked_covers
    page = authed_page
    page.goto(f"{seeded_server}/utilities")
    page.get_by_role("link", name="Rebuild cover cache", exact=False).click(timeout=4000)
    page.get_by_label("Series title").fill(title)
    page.get_by_role("button", name="Search", exact=True).click()
    page.get_by_role("link", name="Preview", exact=True).click()
    expect(page.get_by_text("0 to repair", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Rebuild 2 covers")).to_have_count(0)
    page.get_by_label("Allow online artwork").check()
    page.get_by_role("button", name="Update preview").click()
    expect(page.get_by_text("Skipped issue cover", exact=True)).to_be_visible()
    page.get_by_label("Include skipped issues").check()
    page.get_by_role("button", name="Update preview").click()
    expect(page.get_by_text("2 to repair", exact=True)).to_be_visible()
    expect(page.get_by_text("LOCG: 2", exact=True)).to_be_visible()
    page.get_by_label("Allow online artwork").uncheck()
    expect(page.get_by_role("button", name="Rebuild 2 covers")).to_be_disabled()
    page.get_by_label("Allow online artwork").check()
    assert_no_axe_violations(page, name="cover-rebuild", include=["#cover-rebuild"])
    original_size = page.viewport_size
    page.set_viewport_size({"width": 360, "height": 820})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.set_viewport_size(original_size)
    assert not fetch.called
    page.get_by_role("button", name="Rebuild 2 covers").click()
    expect(page.get_by_text("2 saved", exact=True)).to_be_visible(timeout=12000)
    for url, scope in [(f"series/{sid}", "series"), (f"issues/{iid}", "issue")]:
        page.goto(f"{seeded_server}/{url}")
        image = page.get_by_test_id(f"{scope}-detail-cover-link")
        expect(image).to_be_visible()
        image.click()
        enlarged = page.get_by_alt_text("Cover art")
        expect(enlarged).to_be_visible()
        page.wait_for_function(
            "document.querySelector('img[alt=\"Cover art\"]').naturalWidth === 700"
        )
        assert image.evaluate("el=>el.naturalWidth") <= 320
    fetch.assert_awaited_once_with(external_id)
