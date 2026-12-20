"""A GCD API search can lead to a separately reviewed, offline-managed arc."""

import hashlib
import re
import sqlite3
from contextlib import closing

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from pullbox.database import get_session_factory
from pullbox.models.story_arc import IssueStoryArc, StoryArc
from tests.e2e.conftest import _run_async_blocking, _running_live_server
from tests.e2e.story_arc_timeout_helpers import observe_preview_deadline
from tests.e2e.test_gcd_api_arcs import enable
from tests.e2e.test_gcd_api_arcs import gcd_arc_wire as _gcd_arc_wire
from tests.e2e.test_gcd_api_settings import gcd_flag as _gcd_flag
from tests.e2e.test_gcd_api_settings import gcd_page as _gcd_page
from tests.unit.test_gcd_local_arcs import arc_dump

pytestmark = pytest.mark.e2e
gcd_flag = _gcd_flag
gcd_page = _gcd_page
gcd_arc_wire = _gcd_arc_wire


@pytest.fixture(scope="module")
def live_server(browser_name):
    # Each browser adopts the same real catalog IDs into its own disposable library.
    with _running_live_server() as url:
        yield url


def validate_dump(page, path):
    card = page.get_by_test_id("gcd-local-access")
    card.get_by_label("GCD SQLite database").fill(str(path))
    with page.expect_response("**/sources/gcd_local") as saved:
        card.get_by_role("button", name="Validate and enable GCD").click()
    assert saved.value.ok


async def saved_arc(arc_id):
    async with get_session_factory()() as session:
        arc = await session.get(StoryArc, arc_id)
        members = await session.scalars(
            select(IssueStoryArc)
            .where(IssueStoryArc.story_arc_id == arc_id)
            .order_by(IssueStoryArc.sequence_number)
        )
        return arc.diagnostics["provider_catalog"]["snapshot"]["source"], [
            (
                m.source_issue_id,
                m.resolution_state.value == "skipped",
                bool((m.evidence or {}).get("catalog_review_required")),
                m.sync_eligible,
            )
            for m in members
        ]


def test_local_fallback_add_and_refresh_preserve_review(
    gcd_page, gcd_arc_wire, seeded_server, tmp_path
):
    first = arc_dump(tmp_path / "first.db")
    second = arc_dump(tmp_path / "second.db")
    with closing(sqlite3.connect(second)) as db, db:
        db.execute("DELETE FROM gcd_story_story_arc WHERE story_id=205")
        db.execute("INSERT INTO gcd_story VALUES (208,12,19,0)")
        db.execute("INSERT INTO gcd_story_story_arc VALUES (7,208,4)")
        db.execute("INSERT INTO gcd_issue VALUES (64,2999,'[nn]','',64,0,NULL,'','','',32)")
        db.execute("INSERT INTO gcd_story VALUES (209,64,19,0)")
        db.execute("INSERT INTO gcd_story_story_arc VALUES (8,209,4)")
    before = [hashlib.sha256(path.read_bytes()).digest() for path in (first, second)]
    page = gcd_page
    enable(page)
    page.goto(f"{seeded_server}/settings?tab=metadata")
    validate_dump(page, first)
    gcd_arc_wire["failure"] = True
    page.set_viewport_size({"width": 320, "height": 820})
    page.goto(f"{seeded_server}/story-arcs/add?q=Civil+War")
    grouped = page.locator("#arc-result-gcd_local-4")
    expect(
        grouped.get_by_role("link", name="Preview members of Civil War [Marvel]")
    ).to_have_attribute("href", "/story-arcs/catalog/gcd_local/4")
    expect(grouped.get_by_text("Same catalog ID in GCD API", exact=True)).to_be_visible()
    assert grouped.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    other = page.locator("#arc-result-gcd_local-5")
    expect(other).to_contain_text("Civil War [Other publisher]")
    expect(other).not_to_contain_text("Same catalog ID")
    page.goto(f"{seeded_server}/story-arcs/add?q=Civil+War&source=gcd_api_v2")
    expect(page.get_by_test_id("story-arc-result-card")).not_to_contain_text("Same catalog ID")
    # Keep the new link in the visible-before-settle window for keyboard activation.
    settle_delay = page.evaluate("htmx.config.defaultSettleDelay")
    page.evaluate("htmx.config.defaultSettleDelay = 2000")
    page.get_by_role("link", name="Preview members of Civil War", exact=True).click()
    fallback = page.get_by_role("link", name="Preview with GCD Local")
    expect(fallback).to_be_visible()
    calls_before = gcd_arc_wire["calls"].copy()
    assert "/api/v2/story-arcs/4/issues/" in calls_before
    gcd_arc_wire["detail_unavailable"] = True
    observe_preview_deadline(page)
    page.route("**/story-arcs/catalog/gcd_local/4", lambda route: None)
    page.evaluate("delay => { htmx.config.defaultSettleDelay = delay; }", settle_delay)
    expect(
        page.locator(".htmx-settling").get_by_role("link", name="Preview with GCD Local")
    ).to_be_visible()
    fallback.press("Enter")
    expect(page.get_by_text("Loading story arc members", exact=True)).to_be_visible()
    assert page.evaluate("window.previewReadDeadlines") == [150000]
    expect(
        page.get_by_text("Loading Story Arc members timed out. Try the preview again.")
    ).to_be_visible()
    expect(fallback).to_be_visible()
    assert gcd_arc_wire["calls"] == calls_before
    page.unroute("**/story-arcs/catalog/gcd_local/4")
    fallback.click()
    form = page.get_by_test_id("story-arc-catalog-add-form")
    expect(form.locator("[data-provider-issue-id]")).to_have_count(3)
    form.get_by_role("button", name="Move Other series #1 down", exact=True).click()
    form.get_by_role("checkbox", name="Skip #13b in this arc", exact=True).check()
    form.get_by_label("Library root for new series").click()
    page.get_by_role("option", name=re.compile("E2E Library")).click()
    form.get_by_role("button", name="Add Story Arc", exact=True).click()
    expect(
        page.get_by_text("Story arc added with your reviewed reading order.", exact=False)
    ).to_be_visible()
    expect(page).to_have_url(re.compile(r"/story-arcs/\d+$"))
    arc_url = page.url.split("?")[0]
    arc_id = int(arc_url.rsplit("/", 1)[1])
    source, initial = _run_async_blocking(saved_arc(arc_id))
    assert source == "gcd_local"
    assert [(i, skipped) for i, skipped, _, _ in initial] == [
        ("10", False),
        ("15", False),
        ("11", True),
    ]

    restored = tmp_path / "restored.db"
    restored.write_bytes(first.read_bytes())
    restored.replace(first)
    page.goto(arc_url)
    page.get_by_test_id("story-arc-action-provider-review").click()
    alert = page.get_by_role("alert").filter(has_text="Couldn't finish the update check")
    expect(alert).to_contain_text("could not verify the GCD Local database")
    expect(alert).to_contain_text("Validate and enable GCD")
    expect(alert).to_contain_text("Your chapters, reading order, and files were not changed.")
    expect(page.get_by_role("button", name="Save reviewed changes")).to_have_count(0)
    assert _run_async_blocking(saved_arc(arc_id)) == (source, initial)
    page.get_by_role("dialog", name="Review chapter changes").locator("footer").get_by_role(
        "link", name="Review GCD Local settings"
    ).click()
    expect(page).to_have_url(
        re.compile(rf"/settings\?tab=metadata&gcd_arc_check={arc_id}\.\d+#gcd-local-path$")
    )
    expect(page.get_by_label("GCD SQLite database")).to_be_in_viewport()
    resume = page.get_by_role("link", name="Return to update check")
    expect(resume).to_be_hidden()
    validate_dump(page, second)
    expect(resume).to_be_visible()
    page.reload()
    expect(resume).to_have_attribute("href", f"/story-arcs/{arc_id}/catalog-refresh")
    resume.press("Enter")
    expect(page.get_by_test_id("story-arc-update-hero")).to_contain_text("Compare GCD local")
    expect(page.get_by_test_id("story-arc-update-additions")).to_contain_text("50-x")
    expect(page.get_by_test_id("story-arc-update-additions")).to_contain_text("Unnumbered chapter.")
    removed = page.get_by_test_id("story-arc-update-removals")
    expect(removed.get_by_text("Swamp Thing #13B", exact=True)).to_be_visible()
    expect(removed.get_by_text("Second", exact=True)).to_be_visible()
    expect(removed).to_contain_text("GCD local issue ID 11")
    assert _run_async_blocking(saved_arc(arc_id)) == (source, initial)
    assert gcd_arc_wire["calls"] == calls_before
    page.get_by_label("I reviewed these provider changes").check()
    page.get_by_role("button", name="Save reviewed changes").click()
    expect(page.get_by_text("Provider changes saved.", exact=False)).to_be_visible()
    expect(page).to_have_url(arc_url)
    expect(page.locator('[data-exact-issue-number="[nn]"]')).to_contain_text("Unnumbered chapter")
    source, refreshed = _run_async_blocking(saved_arc(arc_id))
    assert source == "gcd_local" and refreshed[:3] == initial
    assert sorted(refreshed[3:]) == [("12", False, True, False), ("64", False, True, False)]
    # Saving may enrich descriptive fields, but the local member list is authoritative.
    assert set(gcd_arc_wire["calls"][len(calls_before) :]) <= {"/api/v2/story-arcs/4/"}
    assert [hashlib.sha256(path.read_bytes()).digest() for path in (first, second)] == before
