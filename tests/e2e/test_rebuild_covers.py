"""Preview and repair a series with an exact, shared cover, entirely offline."""

import io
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
def linked_covers(seeded_server, monkeypatch, tmp_path, request):
    first = request.node.callspec.params.get("first")
    title = f"Legacy {first}" if first else "Artwork Monthly"
    offset = {None: 0, "series": 100, "issue": 200}[first]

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
    return sid, iid, fetch


@pytest.mark.parametrize("first", ["series", "issue"])
def test_enlarge_upgrades_legacy_thumbnail_only_on_click(
    authed_page, seeded_server, linked_covers, tmp_path, first
):
    sid, iid, fetch = linked_covers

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
    fetch.assert_awaited_once_with(151 if first == "series" else 251)
    for name in ["series.jpg", "issue_001.jpg"]:
        with Image.open(folder / name) as saved:
            assert saved.size == (700, 1050)


def test_preview_rebuild_and_enlarge_local_cover(authed_page, seeded_server, linked_covers):
    sid, iid, fetch = linked_covers
    page = authed_page
    page.goto(f"{seeded_server}/utilities")
    page.get_by_role("link", name="Rebuild cover cache", exact=False).click(timeout=4000)
    page.get_by_label("Series title").fill("Artwork Monthly")
    page.get_by_role("button", name="Search", exact=True).click()
    page.get_by_role("link", name="Preview", exact=True).click()
    expect(page.get_by_text("2 to repair", exact=True)).to_be_visible()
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
    fetch.assert_awaited_once_with(51)
