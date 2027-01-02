"""Download History must reconcile the entire visible query on each HTMX swap."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Page, Route, expect

from tests.e2e.conftest import wait_for_htmx
from tests.e2e.download_history_seed import seed_history_pages
from tests.e2e.pages.downloads import DownloadsPage

if TYPE_CHECKING:
    from tests.e2e.conftest import _LiveServerURL

pytestmark = pytest.mark.e2e

_ACTION = "**/downloads?*"
_POLL = "**/htmx/downloads/history?*"


def _query(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query)


def _applied(page: Page) -> tuple:
    return (
        page.url,
        page.evaluate("history.length"),
        page.locator("#downloads-history-sort-input").input_value(),
        page.locator("#downloads-history-results").get_attribute("hx-get"),
        page.locator("tr[id^='history-item-']").evaluate_all("rows => rows.map(r => r.id)"),
        page.locator("th[aria-sort]").evaluate_all(
            "cells => cells.map(c => [c.innerText, c.ariaSort])"
        ),
        page.get_by_test_id("downloads-history-toolbar").evaluate(
            "form => [...new FormData(form)]"
        ),
        page.get_by_test_id("downloads-history-header-metrics").inner_text(),
        page.get_by_test_id("downloads-footer-dock").inner_text(),
    )


@pytest.mark.parametrize("interaction", ["keyboard", "hover", "details"])
def test_history_poll_waits_for_interaction_to_finish(
    authed_page: Page, seeded_server: str, interaction: str
) -> None:
    page = authed_page
    page.clock.install()
    downloads = DownloadsPage(page, seeded_server)
    downloads.goto(tab="history")
    polls = []
    page.on(
        "request", lambda req: polls.append(req) if "/htmx/downloads/history?" in req.url else None
    )
    if interaction == "keyboard":
        page.get_by_test_id("downloads-history-sort-size").focus()
    elif interaction == "hover":
        downloads.history_table.locator("tbody tr").first.hover()
    else:
        downloads.first_history_error_toggle.click()
        expect(downloads.first_history_error_detail).to_be_visible()
        downloads.tab("queue").focus()
        page.mouse.move(0, 0)
    page.clock.fast_forward(3100)
    assert not polls
    if interaction == "details":
        downloads.first_history_error_toggle.click()
        expect(downloads.first_history_error_detail).not_to_be_visible()
    downloads.tab("queue").focus()
    page.mouse.move(0, 0)
    with page.expect_request(_POLL, timeout=2000):
        page.clock.fast_forward(3100)
    assert len(polls) == 1


def test_history_late_poll_keeps_newly_focused_results(
    authed_page: Page, seeded_server: str
) -> None:
    page = authed_page
    page.clock.install()
    downloads = DownloadsPage(page, seeded_server)
    downloads.goto(tab="history")
    held: list[Route] = []
    page.route(_POLL, held.append, times=1)
    with page.expect_request(_POLL, timeout=3000):
        page.clock.fast_forward(3100)
    original = downloads.history_results.element_handle()
    control = page.get_by_test_id("downloads-history-sort-size")
    control.focus()
    expect(control).to_be_focused()
    with page.expect_response(_POLL):
        held[0].continue_()
    wait_for_htmx(page)
    assert original and original.evaluate("node => node.isConnected")
    expect(control).to_be_focused()


def test_history_failed_sort_keeps_applied_order_and_can_retry(
    authed_page: Page, seeded_server: str
) -> None:
    page = authed_page
    page.goto(seeded_server + "/downloads?tab=history&sort=-size")
    size = page.get_by_test_id("downloads-history-sort-size")
    expect(size).to_be_visible()
    before = _applied(page)
    held: list[Route] = []
    page.route(_ACTION, held.append)
    width = size.evaluate("b => b.offsetWidth")
    with page.expect_request(_ACTION, timeout=3000):
        size.press("Space")
    page.keyboard.press("Space")
    assert _applied(page) == before
    assert len(held) == 1
    expect(size).to_have_attribute("aria-busy", "true", timeout=1000)
    expect(size).to_have_attribute("aria-disabled", "true")
    expect(size).to_be_focused()
    expect(size).to_have_attribute("data-waiting", "", timeout=1000)
    assert size.evaluate("b => b.offsetWidth") == width
    held[0].fulfill(status=503)
    expect(page.locator("#toast-container")).to_contain_text("503")
    expect(size).to_be_enabled()
    expect(size).not_to_have_attribute("aria-busy", "true")
    expect(size).not_to_have_attribute("data-waiting", "")
    assert _applied(page) == before
    expect(page.locator("th[aria-sort=descending]")).to_have_text("Size")
    expect(size).to_have_accessible_name("Size, sort ascending")
    expect(size).to_be_focused()
    page.unroute(_ACTION)
    size.press("Space")
    wait_for_htmx(page)
    expect(page.locator("th[aria-sort=ascending]")).to_have_text("Size")
    expect(size).to_have_accessible_name("Size, sort descending")
    expect(page.locator("tr[id^='history-item-']").first).to_contain_text("Batman 002")
    assert _query(page.url)["sort"] == ["size"]
    assert page.locator("#downloads-history-sort-input").input_value() == "size"


def test_sort_reconciles_a_different_target_and_filter(
    authed_page: Page, seeded_server: str
) -> None:
    """Reuse real markup with alternate IDs and a result filter, without a new app route."""
    page = authed_page
    page.clock.install()

    def alternate_table(route: Route) -> None:
        headers = route.request.headers
        if headers.get("hx-target") == "alternate-results":
            headers["hx-target"] = "downloads-history-results"
        response = route.fetch(
            headers=headers, url=route.request.url.replace("&result=", "&status=")
        )
        html = (
            response.text()
            .replace("downloads-history-filter-form", "alternate-toolbar")
            .replace("downloads-history-results", "alternate-results")
            .replace("downloads-history-empty", "alternate-empty")
            .replace('name="status"', 'name="result"')
        )
        route.fulfill(response=response, body=html)

    page.route(_ACTION, alternate_table)
    page.goto(seeded_server + "/downloads?tab=history")
    downloads = DownloadsPage(page, seeded_server)
    downloads.select_dropdown_option("downloads-history-filter-status", "failed")
    page.wait_for_url("**result=failed*", timeout=4000)
    wait_for_htmx(page)
    page.clock.pause_at(page.evaluate("Date.now() + 500"))
    downloads.history_search_input.fill("No results 98765")
    with page.expect_request(_ACTION, timeout=3000) as next_action:
        page.get_by_test_id("downloads-history-sort-size").press("Enter")
        page.clock.resume()
    assert parse_qs(urlsplit(next_action.value.url).query, keep_blank_values=True) == {
        "tab": ["history"],
        "result": ["failed"],
        "search": ["No results 98765"],
        "sort": ["-size"],
    }
    expect(page.get_by_test_id("alternate-empty")).to_be_focused(timeout=2000)
    page.go_back()
    expect(downloads.history_search_input).to_have_value("")
    page.go_forward()
    expect(downloads.history_search_input).to_have_value("No results 98765")
    expect(downloads.dropdown("downloads-history-filter-status")).to_have_attribute(
        "data-dropdown-value", "failed"
    )


def test_history_empty_sort_moves_focus_to_results(authed_page: Page, seeded_server: str) -> None:
    page = authed_page
    page.clock.install()
    downloads = DownloadsPage(page, seeded_server)
    downloads.goto(tab="history")
    page.clock.pause_at(page.evaluate("Date.now() + 500"))
    downloads.history_search_input.fill("No matching release 98765")
    with page.expect_response(_ACTION, timeout=3000):
        page.get_by_test_id("downloads-history-sort-size").press("Space")
        page.clock.resume()
    expect(downloads.history_empty).to_be_visible()
    expect(downloads.history_empty).to_be_focused(timeout=1000)
    expect(page.locator("#downloads-history-sort-input")).to_have_value("-size")


@pytest.mark.parametrize("delayed", ["poll", "sort"])
def test_history_late_response_cannot_replace_newer_sort_or_move_focus(
    authed_page: Page, seeded_server: str, delayed: str
) -> None:
    page = authed_page
    page.clock.install()
    downloads = DownloadsPage(page, seeded_server)
    downloads.goto(tab="history")
    initial = _applied(page)
    held: list[Route] = []
    first = _POLL if delayed == "poll" else _ACTION
    page.route(re.compile(r"/(?:htmx/downloads/history|downloads)\?"), held.append)
    with page.expect_request(first, timeout=3000):
        if delayed == "poll":
            page.clock.fast_forward(3100)
        else:
            page.get_by_test_id("downloads-history-sort-size").press("Enter")
    assert _applied(page) == initial
    stale = held[0].fetch()
    with page.expect_request(_ACTION, timeout=3000):
        page.get_by_test_id("downloads-history-sort-title").press("Enter")
    downloads.history_search_input.focus()
    with page.expect_response(_ACTION, timeout=3000):
        held[1].continue_()
    page.wait_for_url("**sort=title*", timeout=2500)
    wait_for_htmx(page)
    accepted = _applied(page)
    held[0].fulfill(response=stale)
    wait_for_htmx(page)
    assert _applied(page) == accepted
    assert _query(page.url)["sort"] == ["title"]
    expect(downloads.history_search_input).to_be_focused()
    expect(page.locator("th[aria-sort=ascending]")).to_have_text("Release")
    expect(page.get_by_test_id("downloads-history-sort-title")).to_have_accessible_name(
        "Release, sort descending"
    )
    expect(page.locator("tr[id^='history-item-']").first).to_contain_text("Batman 002")
    assert page.locator("#downloads-history-sort-input").input_value() == "title"
    assert _query(downloads.history_results.get_attribute("hx-get") or "")["sort"] == ["title"]


@pytest.mark.parametrize(
    "field,value,total,sort_first",
    [
        pytest.param("search", "Batman & Flash", 26, False, id="search-then-size"),
        pytest.param("status", "failed", 27, False, id="status-then-size"),
        pytest.param("search", "Batman & Flash", 26, True, id="size-then-search"),
        pytest.param("status", "failed", 27, True, id="size-then-status"),
        pytest.param("search", "", 28, True, id="size-then-clear"),
    ],
)
def test_history_filter_and_sort_submit_the_latest_combination_once(
    authed_page: Page,
    seeded_server: str,
    live_server: _LiveServerURL,
    field: str,
    value: str,
    total: int,
    sort_first: bool,
) -> None:
    page = authed_page
    page.clock.install()
    downloads = DownloadsPage(page, seeded_server)
    size = page.get_by_test_id("downloads-history-sort-size")

    def change_filter() -> None:
        if not value:
            downloads.history_search_clear.click()
        elif field == "search":
            downloads.history_search_input.fill(value)
        else:
            downloads.select_dropdown_option("downloads-history-filter-status", value)

    with seed_history_pages(live_server) as ids:
        initial = "&search=Flash" if not value else ""
        page.goto(seeded_server + "/downloads?tab=history&client=sabnzbd&page=2" + initial)
        expect(size).to_be_visible()
        expect(downloads.history_search_input).to_be_visible()
        before = _applied(page)
        length = page.evaluate("history.length")
        actions: list[str] = []
        page.on(
            "request",
            lambda req: actions.append(req.url) if urlsplit(req.url).path == "/downloads" else None,
        )
        held: list[Route] = []
        # A still-debouncing search must fold into the sort. Any other first request
        # can reach the server but must lose to the newer combination.
        if not sort_first and field == "search":
            page.clock.pause_at(page.evaluate("Date.now() + 500"))
            change_filter()
        else:
            page.route(_ACTION, held.append, times=1)
            with page.expect_request(_ACTION, timeout=3000):
                if sort_first:
                    size.press("Space")
                else:
                    change_filter()
            if sort_first:
                assert _applied(page) == before
            else:
                expect(page.locator("#downloads-history-sort-input")).to_have_value("-updated_at")
            stale = held[0].fetch()
        with page.expect_response(_ACTION, timeout=4000):
            if sort_first:
                change_filter()
            else:
                size.press("Space")
                if field == "search":
                    page.clock.resume()
        page.clock.fast_forward(400)
        wait_for_htmx(page)
        if held:
            held[0].fulfill(response=stale)
            wait_for_htmx(page)
        query = {"sort": ["-size"], "client": ["sabnzbd"]}
        if value:
            query[field] = [value]
        assert _query(page.url) == {"tab": ["history"], **query}
        assert len(actions) == 1 + len(held)
        assert page.evaluate("history.length") == length + 1
        assert _query(actions[-1]) == _query(page.url)
        expect(page.locator("th[aria-sort=descending]")).to_have_text("Size")
        expect(size).to_have_accessible_name("Size, sort ascending")
        expect(page.locator("#downloads-history-sort-input")).to_have_value("-size")
        rows = page.locator("tr[id^='history-item-']")
        expect(rows).to_have_count(25)
        expect(rows.first).to_have_id(f"history-item-{ids[0]}")
        expect(page.get_by_test_id("downloads-history-header-metrics")).to_contain_text(
            f"{total} download-client records"
        )
        expect(page.get_by_test_id("page-dock-status")).to_contain_text(f"{total} records")
        next_page = page.get_by_test_id("series-pagination-page-2")
        for link in ("data-page-url", "hx-get"):
            assert _query(next_page.get_attribute(link) or "") == {
                "tab": ["history"],
                "page": ["2"],
                **query,
            }
        assert _query(downloads.history_results.get_attribute("hx-get") or "") == {
            "page": ["1"],
            **query,
        }
        if field == "search":
            expect(downloads.history_search_input).to_have_value(value)
            if sort_first:
                expect(downloads.history_search_input).to_be_focused()
        else:
            assert downloads.dropdown_value("downloads-history-filter-status") == value
        if not sort_first:
            expect(size).to_be_focused()
