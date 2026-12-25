"""Mocked-provider browser coverage for reviewed Story Arc adoption and refresh."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest
from playwright.sync_api import Page, Route, expect
from sqlalchemy import delete, select

from pullbox.database import get_session_factory
from pullbox.models import StoryArc
from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.conftest import _TEST_COVER_PNG, _run_async_blocking
from tests.e2e.story_arc_file_helpers import configure_arc_file_defaults
from tests.e2e.story_arc_timeout_helpers import observe_preview_deadline
from tests.story_arc_catalog_fixtures import CatalogProvider

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

pytestmark = pytest.mark.e2e


async def _arc_ids() -> tuple[int, ...]:
    async with get_session_factory()() as session:
        return tuple(await session.scalars(select(StoryArc.id)))


async def _remove_created_arcs(existing: tuple[int, ...]) -> None:
    async with get_session_factory().begin() as session:
        await session.execute(delete(StoryArc).where(StoryArc.id.not_in(existing)))


@pytest.fixture
def catalog_provider(
    monkeypatch: pytest.MonkeyPatch, page: Page, seeded_server: str
) -> Generator[CatalogProvider, None, None]:
    # Each browser creates the same fixture identities in the session-scoped DB.
    # Remove only arcs created by this test, never the original library seed.
    existing = _run_async_blocking(_arc_ids())
    page.route(
        "https://comicvine.gamespot.com/a/uploads/story-arcs/42.jpg",
        lambda route: route.fulfill(status=200, content_type="image/png", body=_TEST_COVER_PNG),
    )
    provider = CatalogProvider()
    credential = f"arc-browser-{uuid4().hex}"
    monkeypatch.setattr(
        "pullbox.core.comicvine_key.get_comicvine_api_key", AsyncMock(return_value=credential)
    )
    monkeypatch.setattr(
        "pullbox.providers.metadata.comicvine.ComicVineProvider", lambda **_: provider
    )
    monkeypatch.setattr(
        "pullbox.services.metadata_sources.get_comicvine_api_key",
        AsyncMock(return_value=credential),
    )
    monkeypatch.setattr(
        "pullbox.providers.metadata.sources.ComicVineProvider", lambda *_args, **_kw: provider
    )
    try:
        yield provider
    finally:
        _run_async_blocking(_remove_created_arcs(existing))


@pytest.fixture
def advance_account_clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[timedelta], None]:
    offset = timedelta()
    clock = Mock(wraps=datetime)
    clock.now.side_effect = lambda tz=UTC: datetime.now(tz) + offset
    monkeypatch.setattr("pullbox.services.metadata_account_admission.datetime", clock)

    def advance(duration: timedelta) -> None:
        nonlocal offset
        offset += duration

    return advance


def test_existing_metron_order_preview_and_apply(authed_page, seeded_server):
    from datetime import date

    from pullbox.models.story_arc import IssueStoryArc, StoryArcSourceKind
    from pullbox.services.story_arc_catalog_types import catalog_snapshot
    from tests.unit.test_source_arc_catalog_fetch import CatalogAdapter, fetch

    async def seed():
        adapter = CatalogAdapter(2)
        for item, day in zip(adapter.members, (15, 1), strict=True):
            item.cover_date = date(2024, 1, 1)
            item.store_date = date(2023, 12, day)
        preview = await fetch(adapter)
        async with get_session_factory().begin() as session:
            arc = StoryArc(
                name="Metron order fixture",
                diagnostics={
                    "provider_catalog": {
                        "snapshot": catalog_snapshot(preview),
                        "snapshot_fingerprint": preview.fingerprint,
                    }
                },
            )
            session.add(arc)
            await session.flush()
            session.add(
                IssueStoryArc(
                    story_arc_id=arc.id,
                    sequence_number=2,
                    source_ordinal=0,
                    source_issue_number_text="11",
                    source_series_name="Manual",
                )
            )
            for position, item in zip((1, 3), adapter.members, strict=True):
                session.add(
                    IssueStoryArc(
                        story_arc_id=arc.id,
                        sequence_number=position,
                        source_ordinal=position,
                        source_kind=StoryArcSourceKind.PROVIDER,
                        source_arc_id="42",
                        source_issue_id=item.external_id,
                        source_series_id=item.series_external_id,
                        source_series_name=f"Parent {item.series_external_id}",
                        source_issue_number_text=item.issue_number_text,
                        evidence={"provider": "metron"},
                    )
                )
            return arc.id

    async def cleanup(arc_id):
        async with get_session_factory().begin() as session:
            await session.execute(delete(StoryArc).where(StoryArc.id == arc_id))

    arc_id = seeded_server.run_on_server(seed())
    page = authed_page
    try:
        url = f"{seeded_server}/story-arcs/{arc_id}"
        page.set_viewport_size({"width": 390, "height": 480})
        page.goto(url)
        preview = page.get_by_role("button", name="Preview order changes")
        preview.press("Enter")
        dialog = page.get_by_role("dialog", name="Preview order changes")
        body = dialog.get_by_role("region", name="Order comparison")
        expect(body.get_by_text("2 of 3 chapters would move.")).to_be_visible()
        expect(body.get_by_text("1 chapter stays in place", exact=False)).to_be_visible()
        first = body.get_by_role("row").nth(1)
        expect(first.get_by_role("rowheader")).to_have_text("Parent 43 #2")
        expect(first.get_by_role("cell")).to_have_text(["3", "1"])
        apply = dialog.locator("footer").get_by_role("button", name="Apply publication order")
        expect(apply).to_be_in_viewport()
        before = apply.bounding_box()
        assert body.evaluate("el => {el.scrollTop=el.scrollHeight; return el.scrollTop>0}")
        assert apply.bounding_box() == before and page.url == url
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        expect(preview).to_be_focused()
        preview.click()
        expect(apply).to_be_visible()
        dialog.locator("input[name=fingerprint]").evaluate("el => el.value = '0'.repeat(64)")
        apply.click()
        expect(body.get_by_role("alert")).to_contain_text("Nothing was applied")
        assert page.url == url
        apply.click()
        expect(page.get_by_text("Metron publication order applied.", exact=False)).to_be_visible()
        expect(page).to_have_url(url)
        preview.click()
        expect(body.get_by_text("already in Metron publication order", exact=False)).to_be_visible()
        expect(apply).to_have_count(0)
    finally:
        seeded_server.run_on_server(cleanup(arc_id))


def test_catalog_search_uses_standard_comicvine_loading_popup(
    authed_page: Page, seeded_server: str
) -> None:
    page = authed_page
    held_routes: list[Route] = []

    def hold_search(route: Route) -> None:
        query = parse_qs(urlparse(route.request.url).query).get("q", [""])[0]
        if query:
            held_routes.append(route)
            return
        route.continue_()

    page.route("**/story-arcs/add**", hold_search)
    page.goto(f"{seeded_server}/story-arcs/add", wait_until="networkidle")
    query = page.get_by_label("Story Arc name")
    query.fill("Numbering")
    query.press("Enter")

    indicator = page.get_by_test_id("story-arc-add-results-loading")
    expect(indicator).to_be_visible()
    expect(indicator).to_have_attribute("aria-live", "polite")
    expect(indicator).to_have_attribute("data-comicvine-search-loading-contract", "v1")
    expect(indicator.get_by_text("Searching metadata sources", exact=True)).to_be_visible()
    expect(indicator.get_by_text("Large catalogs can take a moment.", exact=True)).to_be_visible()
    spinner = indicator.locator("svg").first
    expect(spinner).to_have_css("width", "20px")
    expect(spinner).to_have_css("height", "20px")
    assert held_routes

    held_routes.pop().fulfill(
        status=200,
        content_type="text/html",
        body=(
            '<section id="story-arc-add-results" data-testid="story-arc-add-results" '
            'class="add-series-results-shell space-y-3"></section>'
        ),
    )
    page.unroute("**/story-arcs/add**")


def test_catalog_results_use_add_series_card_layout(
    authed_page: Page, seeded_server: str, catalog_provider: CatalogProvider
) -> None:
    page = authed_page
    page.set_viewport_size({"width": 1440, "height": 1000})
    response = page.goto(f"{seeded_server}/story-arcs/add?q=event")
    assert response is not None and response.status == 200
    results = page.get_by_test_id("story-arc-catalog-results")
    card = results.locator(".add-series-result-card").first
    title = card.locator(".add-series-result-title").bounding_box()
    meta = card.locator(".add-series-result-meta").bounding_box()
    action = card.get_by_role("link", name="Preview members of Numbering Event").bounding_box()
    bounds = card.bounding_box()
    assert title and meta and action and bounds
    assert meta["y"] >= title["y"] + title["height"], "Metadata belongs below the title"
    assert abs(bounds["x"] + bounds["width"] - action["x"] - action["width"] - 15) < 2
    expect(card.locator(".add-series-result-description")).to_have_text(
        "A test event across multiple comic series."
    )
    expect(card).not_to_have_class(re.compile(r"add-series-result-card-static"))
    expect(card.locator(".add-series-result-meta")).to_have_text(
        "ComicVine API Fixture Publisher 2 issues"
    )
    expect(results.get_by_text("2 matching Story Arcs", exact=True)).to_have_count(0)
    expect(results.locator("nav")).to_have_count(0)
    unknown = results.locator(".add-series-result-card").nth(1)
    expect(unknown).not_to_contain_text("Publisher unknown")
    expect(unknown).not_to_contain_text("Unknown reported members")

    output = Path("test-results/story-arc-search")
    output.mkdir(parents=True, exist_ok=True)
    for theme in ("dark", "light"):
        toggle = page.get_by_test_id("header-theme-toggle")
        target = f"Switch to {theme} mode"
        if toggle.get_attribute("aria-label") != target:
            toggle.click()
        page.get_by_role("button", name=target, exact=True).click()
        expect(page.locator("html")).to_have_attribute("data-theme", theme)
        assert_no_axe_violations(page, name=f"arc-search-{theme}", include=["#content"])
        page.screenshot(path=str(output / f"{theme}.png"), full_page=True)
    page.set_viewport_size({"width": 390, "height": 844})
    page.emulate_media(reduced_motion="reduce")
    assert page.locator("#content").evaluate(
        "element => element.scrollWidth <= element.clientWidth"
    )
    expect(card.get_by_role("link", name="Preview members of Numbering Event")).to_be_visible()
    assert_no_axe_violations(page, name="arc-search-mobile", include=["#content"])
    page.screenshot(path=str(output / "mobile.png"), full_page=True)


@pytest.mark.parametrize("theme", ["light", "dark", "tron"])
def test_member_preview_shows_loading_until_navigation_and_restores_on_back(
    authed_page: Page, seeded_server: str, catalog_provider: CatalogProvider, theme: str
) -> None:
    page = authed_page
    page.add_init_script(f"localStorage.setItem('pullbox-theme', '{theme}')")
    page.goto(f"{seeded_server}/story-arcs/add?q=event")
    expect(page.locator("html")).to_have_attribute("data-theme", theme)
    held_routes: list[Route] = []
    page.route("**/story-arcs/catalog/**", lambda route: held_routes.append(route))
    preview = page.get_by_role("link", name="Preview members of Numbering Event")
    preview.click()

    indicator = page.get_by_test_id("story-arc-preview-loading")
    expect(indicator).to_be_visible()
    expect(indicator).to_have_attribute("aria-live", "polite")
    expect(indicator.get_by_text("Loading story arc members", exact=True)).to_be_visible()
    expect(indicator.locator("svg").first).to_have_css("width", "20px")
    expect(indicator).to_have_css("opacity", "1")
    assert_no_axe_violations(page, name=f"arc-preview-loading-{theme}", include=["#content"])
    output = Path("test-results/story-arc-preview-loading")
    output.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(output / f"{theme}.png"), full_page=True)
    preview.dispatch_event("click")
    assert len(held_routes) == 1, "Repeated preview clicks must not fetch the catalog twice"

    held_routes.pop().continue_()
    page.unroute("**/story-arcs/catalog/**")
    expect(page.get_by_test_id("story-arc-catalog-preview")).to_be_visible()
    expect(indicator).to_have_count(0)
    page.go_back()
    expect(page.get_by_test_id("story-arc-catalog-results")).to_be_visible()
    expect(page.get_by_test_id("story-arc-preview-loading")).not_to_be_visible()


def test_member_preview_loading_clears_after_network_failure_and_allows_retry(
    authed_page: Page, seeded_server: str, catalog_provider: CatalogProvider
) -> None:
    page = authed_page
    page.goto(f"{seeded_server}/story-arcs/add?q=event")
    held_routes: list[Route] = []
    page.route("**/story-arcs/catalog/**", lambda route: held_routes.append(route))
    preview = page.get_by_role("link", name="Preview members of Numbering Event")
    preview.click()
    indicator = page.get_by_test_id("story-arc-preview-loading")
    expect(indicator).to_be_visible()
    assert len(held_routes) == 1
    held_routes.pop().abort("failed")
    expect(indicator).not_to_be_visible()
    expect(preview).to_be_visible()
    expect(
        page.get_by_text("Could not load story arc members. Try the preview again.", exact=True)
    ).to_be_visible()
    expect(page.locator("#content")).not_to_have_attribute("data-page-swap-phase", "leaving")
    preview.click()
    expect(indicator).to_be_visible()
    assert len(held_routes) == 1
    held_routes.pop().continue_()
    page.unroute("**/story-arcs/catalog/**")
    expect(page.get_by_test_id("story-arc-catalog-preview")).to_be_visible()


def test_stalled_member_preview_returns_to_search_and_can_be_retried(
    authed_page: Page, seeded_server: str, catalog_provider: CatalogProvider
) -> None:
    page = authed_page
    search = f"{seeded_server}/story-arcs/add?q=event"
    page.goto(search)
    observe_preview_deadline(page)
    page.route("**/story-arcs/catalog/**", lambda route: None)
    preview = page.get_by_role("link", name="Preview members of Numbering Event")
    preview.press("Enter")
    indicator = page.get_by_test_id("story-arc-preview-loading")
    expect(indicator).to_be_visible()
    assert page.evaluate("window.previewReadDeadlines") == [150000]
    expect(
        page.get_by_text("Loading Story Arc members timed out. Try the preview again.")
    ).to_be_visible()
    expect(indicator).to_be_hidden()
    expect(page).to_have_url(search)
    expect(page.locator("#content")).not_to_have_attribute("data-page-swap-phase", "leaving")
    page.unroute("**/story-arcs/catalog/**")
    preview.press("Enter")
    expect(page.get_by_test_id("story-arc-catalog-preview")).to_be_visible()


def test_stalled_workspace_retry_keeps_reviewed_choices_without_resubmitting(
    authed_page: Page, seeded_server: str, catalog_provider: CatalogProvider
) -> None:
    page = authed_page
    page.goto(f"{seeded_server}/story-arcs/catalog/42")
    choice = page.get_by_label("Skip #1AU in this arc", exact=True)
    choice.check()
    page.clock.install()
    requests: list[str] = []
    page.route("**/story-arcs/catalog/**", lambda route: requests.append(route.request.method))
    retry = page.get_by_role("button", name="Retry preview", exact=True)
    retry.click()
    expect(retry).to_be_disabled()
    page.clock.fast_forward(120001)
    expect(retry).to_be_disabled()
    page.clock.fast_forward(30000)
    expect(retry).to_be_enabled()
    expect(page.get_by_role("alert").filter(has_text="Retry preview")).to_contain_text(
        "Your edits are still here"
    )
    expect(choice).to_be_checked()
    assert requests == ["GET"]
    page.unroute("**/story-arcs/catalog/**")
    retry.click()
    expect(page.get_by_role("status").filter(has_text="Preview updated")).to_be_visible()
    expect(choice).to_be_checked()


def test_keyboard_catalog_add_and_refresh_preserve_reviewed_order(
    authed_page: Page,
    seeded_server: str,
    catalog_provider: CatalogProvider,
    advance_account_clock: Callable[[timedelta], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = authed_page
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    configure_arc_file_defaults(page, seeded_server, prefix=True)
    page.goto(f"{seeded_server}/story-arcs/add", wait_until="domcontentloaded")
    query = page.get_by_label("Story Arc name")
    query.fill("Numbering")
    cover = page.get_by_role("img", name="Numbering Event")
    expect(cover).to_be_visible()
    expect(cover).to_have_attribute(
        "src", "https://comicvine.gamespot.com/a/uploads/story-arcs/42.jpg"
    )
    expect(page.get_by_role("link", name="Preview members of Numbering Event")).to_be_visible()
    query.press("Tab")
    page.get_by_role("link", name="Preview members of Numbering Event").focus()
    page.keyboard.press("Enter")
    page.wait_for_url("**/story-arcs/catalog/comicvine_api/42")
    expect(
        page.get_by_text("Issues are listed in ComicVine API's returned order.", exact=False)
    ).to_be_visible()
    form = page.get_by_test_id("story-arc-catalog-add-form")
    form.get_by_role("button", name="Move Exact Comics #1000000 down", exact=True).press("Enter")
    expect(form.locator("[data-provider-issue-id]").first).to_have_attribute(
        "data-provider-issue-id", "102"
    )
    canonical_root = form.get_by_label("Library root for new series")
    canonical_root.click()
    page.get_by_role("option").nth(1).click()
    expect(form.get_by_label("Separate folder")).to_have_count(0)
    expect(form.get_by_test_id("story-arc-create-storage")).to_contain_text(
        "Copy issues into arc folders"
    )
    expect(form.get_by_label("I reviewed the reading order")).to_have_count(0)
    assert_no_axe_violations(
        page, name="story-arc-catalog-review", include=["[data-testid='story-arc-catalog-preview']"]
    )
    form.get_by_role("button", name="Add Story Arc", exact=True).click()
    expect(
        page.get_by_text("Story arc added with your reviewed reading order.", exact=False)
    ).to_be_visible()
    expect(page).to_have_url(re.compile(r"/story-arcs/\d+$"))
    arc_url = page.url.split("?", 1)[0]
    page.goto(f"{arc_url}?per_page=1", wait_until="networkidle")
    rows = page.locator('[data-testid="story-arc-reading-order-table"] tbody')
    moved_id = rows.first.get_attribute("data-membership-id")
    assert moved_id
    held_moves: list[Route] = []
    page.route("**/memberships/*/move", lambda route: held_moves.append(route))
    page.evaluate(
        "window.reorderShell = document.querySelector('#content'); window.reorderTable = document.querySelector('[data-testid=story-arc-reading-order-table]')"
    )
    down = rows.first.get_by_role("button", name="Move issue 1AU down", exact=True)
    down.press("Enter")
    expect(down).to_be_disabled()
    expect(rows.first.get_by_role("button", name="Move issue 1AU up", exact=True)).to_be_disabled()
    assert len(held_moves) == 1
    held_moves[0].continue_()
    page.unroute("**/memberships/*/move")
    page.wait_for_url(re.compile(r"page=2"))
    expect(rows.first).to_have_attribute("data-membership-id", moved_id)
    up = rows.first.get_by_role("button", name="Move issue 1AU up", exact=True)
    expect(up).to_be_focused()
    expect(page.get_by_test_id("story-arc-reorder-preview")).to_have_count(0)
    expect(page.get_by_test_id("story-arc-placement-preview")).to_have_count(0)
    expect(page.get_by_test_id("story-arc-placement-state")).to_have_count(0)
    assert page.evaluate(
        "window.reorderShell === document.querySelector('#content') && window.reorderTable === document.querySelector('[data-testid=story-arc-reading-order-table]')"
    )
    with page.expect_response(re.compile(r"/memberships/\d+/move$")) as moved_back:
        up.press("Enter")
    assert moved_back.value.status == 200
    page.wait_for_url(re.compile(r"[?&]page=1(&|$)"))
    expect(rows.first).to_have_attribute("data-membership-id", moved_id)
    expect(rows.first.get_by_role("button", name="Move issue 1AU down", exact=True)).to_be_focused()
    page.route("**/memberships/*/move", lambda route: route.fulfill(status=503, body="Unavailable"))
    rows.first.get_by_role("button", name="Move issue 1AU down", exact=True).click()
    expect(
        page.get_by_role("alert").filter(has_text="The new order could not be confirmed")
    ).to_be_visible()
    expect(rows.first.get_by_role("button", name="Move issue 1AU down", exact=True)).to_be_enabled()
    expect(rows.first).to_have_attribute("data-membership-id", moved_id)
    page.unroute("**/memberships/*/move")
    assert_no_axe_violations(
        page,
        name="story-arc-saved-order",
        include=["[data-testid='story-arc-detail-reading-order-section']"],
    )
    page.goto(arc_url, wait_until="networkidle")
    expect(page.get_by_test_id("story-arc-edit-form")).to_have_count(0)
    expect(page.get_by_test_id("story-arc-add-membership-form")).to_have_count(0)
    expect(page.locator('[data-testid^="story-arc-remove-membership-"]')).to_have_count(0)
    expect(page.get_by_label("Include upcoming issues")).to_have_count(0)
    monitor = page.get_by_role("switch", name="Toggle monitoring for this Story Arc")
    expect(monitor).to_be_visible()
    # Boosted navigation updates the URL before HTMX's settle pass binds the
    # new form. A keyboard press must wait for that pass as well as visibility.
    expect(page.locator("body")).not_to_have_attribute("data-shell-pending", "")
    expect(page.locator("#content .htmx-added, #content.htmx-settling")).to_have_count(0)
    page.wait_for_load_state("load")
    assert errors == []
    help_text = (
        "Monitoring checks for new members and searches for missing issues "
        "starting two days before release. "
        "Parent series monitoring stays unchanged."
    )
    help_description = page.locator("#story-arc-monitor-help")
    expect(help_description).to_have_class("sr-only")
    expect(monitor).to_have_attribute("aria-describedby", "story-arc-monitor-help")
    control = page.get_by_test_id("story-arc-action-monitor-control")
    tooltip = page.locator("#global-tooltip-host .app-tooltip-overlay")
    control.locator(".toggle-switch").hover()
    expect(tooltip).to_be_visible()
    expect(tooltip).to_have_text(help_text)
    page.mouse.move(0, 0)
    expect(tooltip).not_to_be_visible()
    monitor.focus()
    expect(tooltip).to_be_visible()
    expect(tooltip).to_have_text(help_text)
    monitor.press("Escape")
    expect(tooltip).not_to_be_visible()
    expect(monitor).not_to_be_checked()
    assert_no_axe_violations(
        page, name="story-arc-monitor-tooltip", include=["[data-testid='story-arc-detail-hero']"]
    )
    with (
        page.expect_navigation(wait_until="load"),
        page.expect_response(lambda response: "/monitor" in response.url) as monitored,
    ):
        monitor.press("Space")
    assert monitored.value.status in (204, 303), monitored.value.text()
    expect(page.get_by_text("Story arc monitoring updated.", exact=True)).to_be_visible()
    expect(page).to_have_url(arc_url)
    expect(monitor).to_be_checked()
    with page.expect_navigation(wait_until="load"):
        monitor.press("Space")
    expect(monitor).not_to_be_checked()
    members = page.locator("[data-membership-id]")
    expect(members.nth(0)).to_have_attribute("data-exact-issue-number", "1AU")
    expect(members.nth(1)).to_have_attribute("data-exact-issue-number", "1000000")
    expect(page.get_by_label("Issue file template")).to_have_count(0)
    expect(page.get_by_test_id("story-arc-arc-files-summary")).to_contain_text(
        "Copied to arc folder"
    )
    expect(page.get_by_role("link", name="Open issue 1AU")).to_have_attribute(
        "href", re.compile(r"/issues/\d+\?source=story-arc&story_arc_id=\d+")
    )
    held: list[Route] = []
    page.route("**/story-arcs/*/catalog-refresh", lambda route: held.append(route))
    check = page.get_by_test_id("story-arc-action-provider-review")
    expect(check).to_have_accessible_name("Review chapter changes")
    detail_url = page.url
    dialog = page.get_by_role("dialog", name="Review chapter changes")
    with page.expect_request("**/story-arcs/*/catalog-refresh"):
        check.press("Enter")
    expect(check).to_have_attribute("aria-busy", "true")
    expect(check).to_contain_text("Checking…")
    expect(check.locator("svg")).to_have_class(re.compile("animate-spin"))
    indicator = dialog.get_by_test_id("arc-chapter-review-loading")
    spinner = indicator.locator("svg.animate-spin")
    expect(indicator).to_have_attribute("data-comicvine-search-loading-contract", "v1")
    expect(indicator.get_by_text("Checking for chapter changes", exact=True)).to_be_visible()
    expect(spinner).to_be_in_viewport()
    expect(dialog.get_by_role("button", name="Cancel")).to_be_in_viewport()
    assert len(held) == 1
    held[0].abort("failed")
    expect(check).to_have_attribute("aria-busy", "false")
    expect(dialog.get_by_role("alert")).to_contain_text("Could not confirm")
    expect(indicator).to_be_hidden()
    expect(check).to_have_accessible_name("Review chapter changes")
    with page.expect_request("**/story-arcs/*/catalog-refresh"):
        dialog.get_by_role("button", name="Check again").click()
    expect(spinner).to_be_in_viewport()
    assert len(held) == 2
    held[1].continue_()
    expect(page.get_by_text("This story arc is up to date", exact=True)).to_be_visible()
    expect(indicator).to_be_hidden()
    expect(page.get_by_label("I reviewed these provider changes")).to_have_count(0)
    expect(dialog.locator("footer").get_by_role("button", name="Close", exact=True)).to_be_visible()
    assert page.url == detail_url
    assert_no_axe_violations(
        page,
        name="story-arc-updates-current",
        include=["[data-testid='story-arc-catalog-refresh']"],
    )

    # Provider failures and incomplete responses must never look like no changes.
    arc_reads = AsyncMock(wraps=catalog_provider.get_story_arc)
    monkeypatch.setattr(catalog_provider, "get_story_arc", arc_reads)
    catalog_provider.fail = True
    with page.expect_request("**/story-arcs/*/catalog-refresh"):
        dialog.get_by_role("button", name="Check again", exact=True).click()
    expect(spinner).to_be_in_viewport()
    assert len(held) == 3
    held[2].continue_()
    page.unroute("**/story-arcs/*/catalog-refresh")
    expect(dialog.get_by_role("alert")).to_contain_text("Could not finish the story arc")
    expect(page.get_by_text("This story arc is up to date", exact=True)).to_have_count(0)
    expect(page.get_by_test_id("story-arc-update-results")).to_have_count(0)
    failed_reads = arc_reads.await_count
    assert failed_reads > 0
    catalog_provider.fail = False
    catalog_provider.metadata = replace(catalog_provider.metadata, membership_complete=False)
    with page.expect_response(re.compile(r"/catalog-refresh$")):
        dialog.get_by_role("button", name="Check again", exact=True).click()
    expect(dialog.get_by_role("alert")).to_contain_text("unavailable")
    assert arc_reads.await_count == failed_reads, "The durable cooldown must prevent another call"
    advance_account_clock(timedelta(minutes=6))
    dialog.get_by_role("button", name="Check again", exact=True).click()
    expect(dialog.get_by_role("alert")).to_contain_text(re.compile("incomplete", re.I))
    assert arc_reads.await_count > failed_reads, "An expired cooldown admits a recovery probe"
    expect(page.get_by_label("I reviewed these provider changes")).to_have_count(0)
    catalog_provider.metadata = replace(catalog_provider.metadata, membership_complete=True)
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(check).to_be_focused()
    assert page.url == detail_url
    expect(page.get_by_test_id("story-arc-detail-page")).to_be_visible()
    catalog_provider.metadata = replace(
        catalog_provider.metadata, issue_provider_ids=("101", "103")
    )
    check.click()
    expect(page.get_by_text("ComicVine API issue ID 102 — preserved")).to_be_visible()
    additions = page.get_by_test_id("story-arc-update-additions")
    removals = page.get_by_test_id("story-arc-update-removals")
    page.set_viewport_size({"width": 1440, "height": 1000})
    left, right = additions.bounding_box(), removals.bounding_box()
    assert left and right and abs(left["y"] - right["y"]) < 2
    assert right["x"] >= left["x"] + left["width"]
    assert_no_axe_violations(
        page,
        name="story-arc-updates-changes",
        include=["[data-testid='story-arc-catalog-refresh']"],
    )
    page.set_viewport_size({"width": 390, "height": 844})
    page.emulate_media(reduced_motion="reduce")
    left, right = additions.bounding_box(), removals.bounding_box()
    assert left and right and right["y"] >= left["y"] + left["height"]
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
    body = dialog.get_by_role("region", name="Chapter changes")
    save = dialog.locator("footer").get_by_role("button", name="Save reviewed changes")
    expect(save).to_be_in_viewport()
    before_scroll = save.bounding_box()
    assert body.evaluate("el => {el.scrollTop = el.scrollHeight; return el.scrollTop > 0}")
    assert save.bounding_box() == before_scroll
    assert_no_axe_violations(
        page, name="story-arc-updates-narrow", include=["[data-testid='story-arc-catalog-refresh']"]
    )
    # System theme exposes the dark-mode action first, even on a dark OS.
    dialog.get_by_role("button", name="Close", exact=True).click()
    theme_toggle = page.get_by_test_id("header-theme-toggle")
    if theme_toggle.get_attribute("aria-label") == "Switch to dark mode":
        theme_toggle.click()
    page.get_by_role("button", name="Switch to light mode").click()
    expect(page.locator("html")).to_have_attribute("data-theme", "light")
    check.click()
    expect(save).to_be_visible()
    assert_no_axe_violations(
        page, name="story-arc-updates-light", include=["[data-testid='story-arc-catalog-refresh']"]
    )
    dialog.get_by_role("button", name="Close", exact=True).click()
    page.get_by_role("button", name="Switch to dark mode").click()
    page.set_viewport_size({"width": 1440, "height": 1000})
    check.click()
    page.get_by_label("I reviewed these provider changes").check()
    page.get_by_role("button", name="Save reviewed changes").click()
    expect(page.get_by_text("Provider changes saved.", exact=False)).to_be_visible()
    expect(page).to_have_url(arc_url)
    expect(page.locator("[data-membership-id]")).to_have_count(3)
    expect(page.locator("[data-membership-id]").nth(0)).to_have_attribute(
        "data-exact-issue-number", "1AU"
    )
    # URL/rows appear before the boosted navigation's settle and scroll reset.
    expect(page.locator("#content .htmx-added, #content.htmx-settling")).to_have_count(0)
    review_toggle = page.get_by_role("button", name="Review issue 2 match")
    expect(review_toggle).to_have_attribute("aria-expanded", "false")
    review_toggle.click()
    expect(review_toggle).to_have_attribute("aria-expanded", "true")
    review_toggle.click()
    page.get_by_role("link", name="Review chapter 3").click()
    expect(review_toggle).to_be_focused()
    expect(review_toggle).to_have_attribute("aria-expanded", "true")
    expect(page.get_by_role("button", name="Confirm reading order")).to_be_visible()
    expect(page.get_by_role("button", name="Search library")).to_have_count(0)
    page.get_by_role("button", name="Confirm reading order").click()
    expect(page.get_by_text("Story arc entry matched to the canonical issue.")).to_be_visible()
    expect(page).not_to_have_url(re.compile("notice="))
    expect(page.get_by_role("button", name="Review issue 2 match")).to_have_count(0)
    page.goto(f"{seeded_server}/story-arcs/add")
    page.get_by_label("Story Arc name").fill("Numbering")
    expect(page.get_by_test_id("story-arc-existing-title-link")).to_have_attribute(
        "href", arc_url.removeprefix(seeded_server)
    )
    expect(page.get_by_test_id("story-arc-existing-cover-link")).to_have_attribute(
        "href", arc_url.removeprefix(seeded_server)
    )
    expect(page.get_by_test_id("story-arc-result-card").first).to_contain_text("In Library")
    assert errors == []


def test_catalog_add_is_enabled_and_explains_missing_root(
    authed_page: Page, seeded_server: str, catalog_provider: CatalogProvider
) -> None:
    page = authed_page
    submitted: list[str] = []
    page.on(
        "request",
        lambda request: submitted.append(request.url) if request.method == "POST" else None,
    )
    page.goto(f"{seeded_server}/story-arcs/catalog/80")
    form = page.get_by_test_id("story-arc-catalog-add-form")
    add = form.locator('button[type="submit"]')
    expect(add).to_be_enabled()
    expect(add).to_have_text("Add Story Arc")
    expect(form.get_by_label("I reviewed the reading order")).to_have_count(0)
    add.click()
    error = page.get_by_test_id("story-arc-preview-submit-error")
    expect(error).to_have_text("Choose a library root for new series before adding this Story Arc.")
    expect(error).to_be_focused()
    assert submitted == []
    expect(add).to_be_enabled()

    page.get_by_label("Library root for new series").click()
    page.get_by_role("option").nth(1).click()
    expect(error).not_to_be_visible()
    held: list[Route] = []
    page.route("**/story-arcs/catalog/comicvine_api/80", lambda route: held.append(route))
    with page.expect_request("**/story-arcs/catalog/comicvine_api/80"):
        add.click()
    expect(add).to_be_disabled()
    expect(page.get_by_role("button", name="Retry preview")).to_be_disabled()
    assert len(held) == 1
    assert held[0].request.method == "POST"
    held.pop().fulfill(status=503, body="Temporarily unavailable")
    expect(add).to_be_enabled()


def test_catalog_add_explains_no_available_roots(
    authed_page: Page,
    seeded_server: str,
    catalog_provider: CatalogProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "pullbox.ui.story_arc_source_routes.load_story_arc_placement_roots",
        AsyncMock(return_value=((), False)),
    )
    page = authed_page
    page.goto(f"{seeded_server}/story-arcs/catalog/81")
    add = page.get_by_role("button", name="Add Story Arc", exact=True)
    expect(add).to_be_enabled()
    add.click()
    error = page.get_by_test_id("story-arc-preview-submit-error")
    expect(error).to_contain_text("No managed library root is available")
    expect(error).to_contain_text("Settings > Media Management > Library roots")
    expect(error).to_be_focused()
    expect(add).to_be_enabled()


def test_catalog_partial_failure_and_retry_are_visible(
    authed_page: Page,
    seeded_server: str,
    catalog_provider: CatalogProvider,
    advance_account_clock: Callable[[timedelta], None],
) -> None:
    page = authed_page
    catalog_provider.metadata = replace(
        catalog_provider.metadata, membership_complete=False, declared_issue_count=3
    )
    page.goto(f"{seeded_server}/story-arcs/catalog/99")
    expect(page.get_by_role("alert")).to_contain_text("Incomplete member list")
    add = page.get_by_role("button", name="Add Story Arc", exact=True)
    expect(add).to_be_enabled()
    submitted: list[str] = []
    page.on(
        "request",
        lambda request: submitted.append(request.url) if request.method == "POST" else None,
    )
    add.click()
    expect(page.get_by_test_id("story-arc-preview-submit-error")).to_contain_text(
        "Retry preview to load all issues"
    )
    assert submitted == []
    catalog_provider.fail = True
    page.get_by_role("button", name="Retry preview").click()
    expect(page.get_by_test_id("story-arc-preview-submit-error")).not_to_be_visible()
    expect(page.get_by_role("alert")).to_contain_text("Could not finish the story arc")
    catalog_provider.fail = False
    catalog_provider.metadata = replace(
        catalog_provider.metadata, membership_complete=True, declared_issue_count=2
    )
    advance_account_clock(timedelta(minutes=6))
    page.get_by_role("button", name="Retry preview").click()
    expect(page.get_by_test_id("story-arc-catalog-add-form")).to_be_visible()
    page.set_viewport_size({"width": 640, "height": 900})
    page.emulate_media(reduced_motion="reduce")
    assert_no_axe_violations(
        page, name="story-arc-catalog-narrow", include=["[data-testid='story-arc-catalog-preview']"]
    )


def test_preview_pagination_retry_and_add_keep_all_page_choices(
    authed_page: Page,
    seeded_server: str,
    catalog_provider: CatalogProvider,
    advance_account_clock: Callable[[timedelta], None],
) -> None:
    page = authed_page
    catalog_provider.metadata = replace(
        catalog_provider.metadata,
        issue_provider_ids=tuple(str(number) for number in range(101, 152)),
        declared_issue_count=51,
        title="Paged Event",
    )
    errors: list[str] = []
    requests: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("request", lambda request: requests.append(request.url))
    page.goto(f"{seeded_server}/story-arcs/catalog/77")
    workspace = page.get_by_test_id("story-arc-catalog-preview")
    table = page.get_by_test_id("story-arc-preview-table")
    expect(table.locator("tr[data-provider-issue-id]")).to_have_count(25)
    workspace.evaluate("element => element.previewIdentity = 'preserved'")
    expect(table.get_by_role("spinbutton")).to_have_count(0)
    first = table.locator('[data-provider-issue-id="101"]')
    expect(
        first.get_by_role("button", name="Move Exact Comics #1000000 up", exact=True)
    ).to_be_disabled()
    first.get_by_role("button", name="Move Exact Comics #1000000 down", exact=True).press("Enter")
    expect(first.locator("[data-reading-position]")).to_have_text("2")
    expect(
        first.get_by_role("button", name="Move Exact Comics #1000000 down", exact=True)
    ).to_be_focused()
    expect(table.locator("[data-provider-issue-id]").first).to_have_attribute(
        "data-provider-issue-id", "102"
    )
    page.get_by_label("Skip #1AU in this arc", exact=True).check()
    page.get_by_label("Library root for new series").click()
    page.get_by_role("option").nth(1).click()
    page.get_by_role("switch", name="Monitor this story arc").press("Space")
    # The last visible row can move down across the page boundary. Follow it,
    # retain keyboard focus, and allow moving straight back to the previous page.
    boundary = table.locator('[data-provider-issue-id="125"]')
    boundary.get_by_role("button", name="Move Exact Comics #24 down", exact=True).press("Enter")
    expect(boundary.locator("[data-reading-position]")).to_have_text("26")
    expect(
        boundary.get_by_role("button", name="Move Exact Comics #24 down", exact=True)
    ).to_be_focused()
    expect(table.locator("[data-provider-issue-id]").first).to_have_attribute(
        "data-provider-issue-id", "125"
    )
    boundary.get_by_role("button", name="Move Exact Comics #24 up", exact=True).press("Enter")
    expect(boundary.locator("[data-reading-position]")).to_have_text("25")
    expect(table.locator("[data-provider-issue-id]").last).to_have_attribute(
        "data-provider-issue-id", "125"
    )
    boundary.get_by_role("button", name="Move Exact Comics #24 down", exact=True).click()
    page.get_by_label("Skip #26 in this arc", exact=True).check()
    page.get_by_test_id("series-pagination-prev").click()
    expect(first.locator("[data-reading-position]")).to_have_text("2")
    expect(page.get_by_label("Skip #1AU in this arc", exact=True)).to_be_checked()
    # Paging is entirely local, without fetching the provider or replacing the shell.
    assert sum(url.endswith("/story-arcs/catalog/77") for url in requests) == 1
    assert workspace.evaluate("element => element.previewIdentity") == "preserved"

    page.get_by_role("button", name="Retry preview").click()
    expect(workspace.get_by_role("status")).to_contain_text(
        "Your reading order, skips, and settings were kept"
    )
    expect(first.locator("[data-reading-position]")).to_have_text("2")
    expect(page.get_by_role("switch", name="Monitor this story arc")).to_be_checked()
    catalog_provider.fail = True
    page.get_by_role("button", name="Retry preview").click()
    expect(page.get_by_role("alert")).to_contain_text("Could not finish the story arc")
    expect(first.locator("[data-reading-position]")).to_have_text("2")
    expect(page.get_by_role("button", name="Add Story Arc", exact=True)).to_be_enabled()
    catalog_provider.fail = False
    catalog_provider.metadata = replace(
        catalog_provider.metadata,
        issue_provider_ids=tuple(str(number) for number in range(101, 153) if number != 103),
    )
    advance_account_clock(timedelta(minutes=6))
    page.get_by_role("button", name="Retry preview").click()
    expect(workspace.get_by_role("status")).to_contain_text("1 added, 1 no longer listed")
    expect(first.locator("[data-reading-position]")).to_have_text("2")
    assert workspace.evaluate("element => element.previewIdentity") == "preserved"
    page.get_by_label("Items per page").click()
    page.get_by_role("option", name="100", exact=True).click()
    expect(table.locator("tr[data-provider-issue-id]")).to_have_count(51)
    expect(boundary.locator("[data-reading-position]")).to_have_text("25")
    expect(page.get_by_label("Skip #26 in this arc", exact=True)).to_be_checked()
    expect(table.locator('[data-provider-issue-id="152"] [data-reading-position]')).to_have_text(
        "51"
    )
    expect(
        page.get_by_role("button", name="Move Exact Comics #51 down", exact=True)
    ).to_be_disabled()
    expect(table.locator("[data-reading-position]")).to_have_text(
        [str(number) for number in range(1, 52)]
    )
    expect(page.get_by_test_id("page-dock-pagination")).not_to_be_visible()
    page.get_by_role("switch", name="Monitor this story arc").press("Space")
    with page.expect_request(
        lambda request: (
            request.method == "POST" and "/story-arcs/catalog/comicvine_api/77" in request.url
        )
    ) as submitted:
        page.get_by_role("button", name="Add Story Arc", exact=True).click()
    expect(
        page.get_by_text("Story arc added with your reviewed reading order.", exact=False)
    ).to_be_visible()
    expect(page).to_have_url(re.compile(r"/story-arcs/\d+$"))
    body = submitted.value.post_data or ""
    assert body.count('name="issue_provider_ids"') == 51
    assert body.count('name="skipped_issue_provider_ids"') == 2
    submitted_ids = re.findall(r'name="issue_provider_ids"\r\n\r\n([^\r]+)', body)
    assert submitted_ids[:2] == ["102", "101"]
    assert submitted_ids[23:25] == ["126", "125"]
    assert submitted_ids[-1] == "152" and "103" not in submitted_ids
    assert re.findall(r'name="reading_orders"\r\n\r\n([^\r]+)', body) == [
        str(number) for number in range(1, 52)
    ]
    assert re.findall(r'name="skipped_issue_provider_ids"\r\n\r\n([^\r]+)', body) == ["102", "127"]
    assert 'name="order_reviewed"' not in body
    assert errors == []


@pytest.mark.parametrize("provider_id, initial_position", [("124", 24), ("125", 25)])
@pytest.mark.parametrize("next_control", ["up", "monitor"])
def test_preview_reorder_does_not_override_new_keyboard_focus(
    authed_page: Page,
    seeded_server: str,
    catalog_provider: CatalogProvider,
    provider_id: str,
    initial_position: int,
    next_control: str,
) -> None:
    page = authed_page
    catalog_provider.metadata = replace(
        catalog_provider.metadata,
        issue_provider_ids=tuple(str(number) for number in range(101, 152)),
        declared_issue_count=51,
    )
    page.goto(f"{seeded_server}/story-arcs/catalog/177")
    row = page.locator(f'[data-provider-issue-id="{provider_id}"]')
    expect(row).to_be_visible()
    expect(row.locator("[data-reading-position]")).to_have_text(str(initial_position))
    next_selector = (
        f'[data-provider-issue-id="{provider_id}"] [data-order-direction="up"]'
        if next_control == "up"
        else "#catalog-monitored"
    )
    # Put the user's next focus change between Alpine's DOM update and its
    # deferred focus restoration, including a move across the page boundary.
    rendered_position = row.evaluate(
        """async (row, nextSelector) => {
            const id = row.dataset.providerIssueId;
            const down = row.querySelector('[data-order-direction="down"]');
            down.focus();
            down.click();
            await Promise.resolve();
            const moved = document.querySelector(`[data-provider-issue-id="${id}"]`);
            document.querySelector(nextSelector).focus();
            const position = moved.querySelector('[data-reading-position]').textContent;
            await Alpine.nextTick();
            return position;
        }""",
        next_selector,
    )
    assert rendered_position == str(initial_position + 1)
    expect(page.locator(next_selector)).to_be_focused()
    if next_control == "monitor":
        page.keyboard.press("Space")
        expect(page.get_by_role("switch", name="Monitor this story arc")).to_be_checked()
        expect(row.locator("[data-reading-position]")).to_have_text(str(initial_position + 1))
        return
    page.keyboard.press("Enter")
    expect(row.locator("[data-reading-position]")).to_have_text(str(initial_position))


def test_preview_reorder_restores_focus_to_enabled_direction_at_list_ends(
    authed_page: Page, seeded_server: str, catalog_provider: CatalogProvider
) -> None:
    page = authed_page
    page.goto(f"{seeded_server}/story-arcs/catalog/178")
    row = page.locator('[data-provider-issue-id="101"]')
    expect(row).to_be_visible()
    down = row.locator('[data-order-direction="down"]')
    up = row.locator('[data-order-direction="up"]')
    expect(row.locator("[data-reading-position]")).to_have_text("1")
    down.press("Enter")
    expect(row.locator("[data-reading-position]")).to_have_text("2")
    expect(down).to_be_disabled()
    expect(up).to_be_focused()
    page.keyboard.press("Enter")
    expect(row.locator("[data-reading-position]")).to_have_text("1")
    expect(up).to_be_disabled()
    expect(down).to_be_focused()


def test_dropdown_selection_does_not_restore_focus_after_user_moves_on(
    authed_page: Page, seeded_server: str, catalog_provider: CatalogProvider
) -> None:
    page = authed_page
    page.goto(f"{seeded_server}/story-arcs/catalog/179")
    root = page.get_by_label("Library root for new series")
    root.click()
    option = page.locator("[data-dropdown-select-panel]:visible [data-dropdown-option]").nth(1)
    move_down = page.locator('[data-provider-issue-id="101"] [data-order-direction="down"]')
    option.evaluate(
        """async (option, targetSelector) => {
            option.click();
            document.querySelector(targetSelector).focus();
            await Alpine.nextTick();
        }""",
        '[data-provider-issue-id="101"] [data-order-direction="down"]',
    )
    expect(move_down).to_be_focused()
    page.keyboard.press("Enter")
    expect(page.locator('[data-provider-issue-id="101"] [data-reading-position]')).to_have_text("2")


def test_preview_reorder_single_member_and_pending_retry_are_disabled(
    authed_page: Page, seeded_server: str, catalog_provider: CatalogProvider
) -> None:
    page = authed_page
    catalog_provider.metadata = replace(
        catalog_provider.metadata, issue_provider_ids=("101",), declared_issue_count=1
    )
    page.goto(f"{seeded_server}/story-arcs/catalog/79")
    controls = page.get_by_test_id("story-arc-preview-table").locator(
        "[data-order-controls] button"
    )
    expect(controls).to_have_count(2)
    expect(controls.nth(0)).to_be_disabled()
    expect(controls.nth(1)).to_be_disabled()
    catalog_provider.metadata = replace(
        catalog_provider.metadata, issue_provider_ids=("101", "102"), declared_issue_count=2
    )
    retry = page.get_by_role("button", name="Retry preview", exact=True)
    retry.click()
    expect(controls).to_have_count(4)
    expect(controls.nth(1)).to_be_enabled()
    held: list[Route] = []
    page.route("**/story-arcs/catalog/comicvine_api/79", lambda route: held.append(route))
    with page.expect_request("**/story-arcs/catalog/comicvine_api/79"):
        retry.click()
    expect(retry).to_be_disabled()
    for index in range(4):
        expect(controls.nth(index)).to_be_disabled()
    held.pop().continue_()
    expect(retry).to_be_enabled()
    expect(controls.nth(1)).to_be_enabled()


def test_preview_workspace_layout_and_accessibility(
    authed_page: Page, seeded_server: str, catalog_provider: CatalogProvider
) -> None:
    page = authed_page
    page.set_viewport_size({"width": 1440, "height": 1100})
    page.goto(f"{seeded_server}/story-arcs/catalog/78")
    workspace = page.get_by_test_id("story-arc-catalog-preview")
    expect(page.get_by_test_id("story-arc-preview-footer-dock")).to_be_visible()
    expect(page.locator("[data-provider-issue-id]")).to_have_count(2)
    add = page.get_by_role("button", name="Add Story Arc", exact=True).bounding_box()
    retry = page.get_by_role("button", name="Retry preview").bounding_box()
    cancel = page.get_by_role("link", name="Cancel", exact=True).bounding_box()
    assert add and retry and cancel
    assert abs(add["y"] - retry["y"]) < 2 and abs(cancel["y"] - retry["y"]) < 2
    assert add["x"] < retry["x"] < cancel["x"]
    output = Path("test-results/story-arc-preview")
    output.mkdir(parents=True, exist_ok=True)
    for theme in ("dark", "light"):
        toggle = page.get_by_test_id("header-theme-toggle")
        target = f"Switch to {theme} mode"
        if toggle.get_attribute("aria-label") != target:
            toggle.click()
        page.get_by_role("button", name=target, exact=True).click()
        expect(page.locator("html")).to_have_attribute("data-theme", theme)
        assert_no_axe_violations(
            page, name=f"arc-preview-{theme}", include=["#content", "#page-footer-dock"]
        )
        page.screenshot(path=str(output / f"{theme}.png"), full_page=True)
    page.set_viewport_size({"width": 390, "height": 844})
    page.emulate_media(reduced_motion="reduce")
    assert page.locator("#content").evaluate(
        "element => element.scrollWidth <= element.clientWidth"
    )
    expect(workspace.get_by_role("button", name="Retry preview")).to_be_visible()
    assert_no_axe_violations(
        page, name="arc-preview-mobile", include=["#content", "#page-footer-dock"]
    )
    page.screenshot(path=str(output / "mobile.png"), full_page=True)
