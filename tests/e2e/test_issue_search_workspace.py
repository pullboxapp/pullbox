"""Exercise the production Issue Search route, controller and rendered result batches."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Page, Route, expect

pytestmark = pytest.mark.e2e


def _html(matches: int = 0, rejected: int = 0, *, failure: bool = False, dc: bool = False) -> str:
    from pullbox.ui.issue_search import dc_release, release_row
    from pullbox.ui.series_detail_routes import _templates
    from tests.ui.test_search_results_ui import _dc_candidate

    issue = {"id": 1, "series_id": 1, "issue_number": 1, "has_library_file": False}
    rows = []
    for i in range(matches + rejected):
        bad = i >= matches
        item = {
            "title": "Signal 001.cbz" if not bad else "Wrong series 005.cbz",
            "indexer_name": f"Source {i:02}",
            "indexer_id": i + 1,
            "download_url": f"https://indexer.invalid/{bad}/{i}",
            "method": "Torrent",
            "source_kind": "indexer",
            "size_bytes": 0 if i == 0 else None if i == 1 else i * 1000,
            "confidence": "high" if i == 0 else "low",
            "quality_score": 10 if i == 0 else 90,
            "is_torrent": True,
            "auto_grabbable": i == 0,
            "seeders": 4,
            "leechers": 2,
            "match_details": {"parsed_issue": 1, "series_similarity": 1, "match_type": "exact"},
            "rejection_reason": "Wrong publisher" if bad else None,
            "coverage": ["1", "2"] if i == 2 else ["1"],
        }
        rows.append(release_row(item, issue=issue, rejected=bad, search_log_id=17))
    if dc:
        for token in ("first", "second"):
            rows.append(dc_release(_dc_candidate(8), issue=issue, token=token, rejected=False))
    return (
        _templates()
        .get_template("partials/issue_search_results.html")
        .render(
            rows=rows,
            search_log_id=17,
            failures=[{"retry": "indexer:12", "name": "Atlas", "code": "timeout"}]
            if failure
            else [],
            partial=failure,
            search_time_ms=45,
            dc=dc,
        )
    )


def _open(page: Page, server: str, body: str, *, stream: bool = False) -> list[str]:
    events: list[str] = []

    def results(route: Route) -> None:
        events.append(route.request.url)
        route.fulfill(
            content_type="text/html",
            body=_html(19) if "retry_source=" in route.request.url else body,
        )

    page.route("**/htmx/issues/1/search-results*", results)
    page.route(
        "**/htmx/issues/1/dc-search-status*", lambda r: r.fulfill(json={"available": stream})
    )
    page.on("request", lambda req: events.append(req.url) if req.method == "POST" else None)
    page.goto(server + "/issues/1/search?origin=series&return_query=page%3D2")
    expect(page.get_by_test_id("issue-search-page")).to_be_visible()
    return events


def test_issue_search_route_opens_without_the_modal(authed_page: Page, seeded_server: str) -> None:
    page = authed_page
    page.goto(seeded_server + "/issues/1/search")
    expect(page.get_by_role("heading", name="Issue Search", exact=True)).to_be_visible(timeout=1500)
    expect(page.get_by_test_id("issue-search-page")).to_have_count(1)
    expect(page.get_by_test_id("issue-search-modal")).to_have_count(0)
    expect(page.get_by_test_id("issue-search-back")).to_have_attribute(
        "href", "/issues/1#issue-search-origin-1"
    )
    expect(page.get_by_test_id("page-footer-dock")).to_have_count(1)


def test_sort_tabs_inspect_and_retry_preserve_the_accepted_snapshot(
    authed_page: Page, seeded_server: str
) -> None:
    page = authed_page
    page.set_viewport_size({"width": 1440, "height": 760})
    events = _open(page, seeded_server, _html(18, 18, failure=True))
    matches = page.get_by_role("table", name="Matches")
    rejected = page.get_by_role("table", name="Rejected")
    rows = matches.locator("tbody tr")
    expect(rows).to_have_count(18)
    expect(rows.nth(2).get_by_role("button", name="Review", exact=True)).to_be_visible()
    expect(rows.first.get_by_role("button", name="Grab", exact=True)).to_be_visible()
    initial = rows.first.get_attribute("data-row-key")
    size = matches.locator('[data-local-sort="size"]')
    size.press("Enter")
    expect(rows.first).to_contain_text("Source 17")
    expect(rows.last).to_contain_text("Source 01")
    size.press("Space")
    expect(size).to_be_focused()
    expect(rows.first).to_have_attribute("data-row-key", initial)
    expect(rows.last).to_contain_text("Source 01")
    matches.locator('[data-local-sort="confidence"]').click()
    expect(rows.first).to_have_attribute("data-row-key", initial)
    rows.first.locator("[data-inspect]").click()
    expect(page.locator("[data-release-inspector]")).to_contain_text("Source 00")
    page.keyboard.press("Escape")
    expect(rows.first.locator("[data-inspect]")).to_be_focused()
    size.press("Enter")
    matches.evaluate("t => t.parentElement.scrollTop=115")
    page.get_by_role("tab", name="Rejected").click()
    rejected.locator('[data-local-sort="source"]').click()
    expect(rejected.locator("tbody tr").first).to_contain_text("Wrong publisher")
    rejected.evaluate("t => t.parentElement.scrollTop=80")
    page.get_by_role("tab", name="Matches").click()
    assert matches.evaluate("t => t.parentElement.scrollTop") == 115
    expect(rows.first).to_contain_text("Source 17")
    assert len(events) == 1
    page.get_by_role("button", name="Retry Atlas").click()
    show = page.locator("[data-show-new]")
    expect(show).to_have_text("Show 1 new")
    expect(rows).to_have_count(18)
    assert len(events) == 2
    query = parse_qs(urlsplit(events[-1]).query)
    assert query["retry_source"] == ["indexer:12"] and query["retry_log_id"] == ["17"]
    show.click()
    expect(rows).to_have_count(19)
    expect(rows.first).to_contain_text("Source 18")
    assert matches.evaluate("t => t.parentElement.scrollTop") == 115
    page.get_by_role("tab", name="Rejected").click()
    expect(rejected.locator("th[aria-sort=ascending]")).to_have_text("Source")
    assert rejected.evaluate("t => t.parentElement.scrollTop") == 80
    assert len(events) == 2


@pytest.mark.parametrize("manual", [False, True])
def test_rejected_fallback_waits_for_dc_and_respects_tab_intent(
    authed_page: Page, seeded_server: str, manual: bool
) -> None:
    page = authed_page
    stream: list[Route] = []
    page.route("**/htmx/issues/1/dc-search-results*", lambda r: stream.append(r))
    with page.expect_request("**/htmx/issues/1/dc-search-results*"):
        _open(page, seeded_server, _html(rejected=2), stream=True)
    matches = page.get_by_role("tab", name="Matches")
    expect(matches).to_have_attribute("aria-selected", "true")
    if manual:
        matches.click()
    stream[0].fulfill(
        content_type="text/event-stream",
        body="data: " + json.dumps({"kind": "results", "html": _html()}) + "\n\n",
    )
    expect(page.get_by_test_id("issue-search-page")).to_have_attribute("aria-busy", "false")
    expect(matches).to_have_attribute("aria-selected", str(manual).lower())
    matches.click()
    page.get_by_role("searchbox").fill("nothing")
    expect(matches).to_have_attribute("aria-selected", "true")


def test_late_dc_batch_merges_by_identity_and_only_on_request(
    authed_page: Page, seeded_server: str
) -> None:
    page = authed_page
    stream: list[Route] = []
    page.route("**/htmx/issues/1/dc-search-results*", lambda r: stream.append(r))
    with page.expect_request("**/htmx/issues/1/dc-search-results*"):
        events = _open(page, seeded_server, _html(5, 2), stream=True)
    table = page.get_by_role("table", name="Matches")
    table.locator('[data-local-sort="size"]').click()
    stream[0].fulfill(
        content_type="text/event-stream",
        body="data: " + json.dumps({"kind": "results", "html": _html(dc=True)}) + "\n\n",
    )
    show = page.locator("[data-show-new]")
    expect(show).to_have_text("Show 1 new")
    expect(table.locator("tbody tr")).to_have_count(5)
    show.click()
    expect(table.locator("tbody tr")).to_have_count(6)
    first = table.locator("tbody tr").first
    expect(first).to_contain_text("Direct Connect")
    expect(first).to_contain_text("1 / 2")
    expect(first.locator("button[data-dc-route-token]")).to_have_attribute(
        "data-dc-route-token", "first"
    )
    page.get_by_role("searchbox").fill("invisible")
    expect(page.get_by_role("tab", name="Matches")).to_have_attribute("aria-selected", "true")
    assert len(events) == 1


def test_blocked_title_cannot_return_on_sort(authed_page: Page, seeded_server: str) -> None:
    from tests.e2e.issue_search_batch import batch_html, release

    page = authed_page
    page.route("**/api/v1/blocklist", lambda r: r.fulfill(json={}))
    _open(
        page,
        seeded_server,
        batch_html(
            release(title="Signal 001.cbz"), release(source="Other", title="Signal 001 HQ.cbz")
        ),
    )
    table = page.get_by_role("table", name="Matches")
    table.locator("[data-inspect]").first.click()
    page.get_by_role("button", name="Block", exact=True).click()
    page.get_by_role("dialog", name="Block release?").get_by_role("button", name="Block").click()
    expect(table.locator("tbody tr")).to_have_count(1, timeout=1500)
    table.locator('[data-local-sort="size"]').click()
    expect(table.locator("tbody tr")).to_have_count(1)
    expect(table.locator("tbody tr")).to_contain_text("Other")


def test_results_reflow_preserves_actions_and_coverage(
    authed_page: Page, seeded_server: str
) -> None:
    page = authed_page
    _open(page, seeded_server, _html(6, 2, failure=True))
    panel = page.locator("#panel-matches")
    first = panel.locator("tbody tr").first
    for width in [1440, 1024, 390, 320]:
        page.set_viewport_size({"width": width, "height": 768})
        size = panel.locator("[data-local-sort=size]")
        size.press("Enter")
        expect(size).to_be_focused(timeout=1500)
        assert panel.locator("thead [data-local-sort]").evaluate_all("""buttons =>
            buttons.length === 5 && buttons.every(b =>
                b.querySelector('svg').getBoundingClientRect().left >
                b.querySelector('span').getBoundingClientRect().right)
        """)
        expect(panel.get_by_text("Pack · 1, 2", exact=True).first).to_be_visible(timeout=1500)
        assert panel.evaluate("p => p.scrollWidth <= p.clientWidth + 1")
        first.locator("[data-inspect]").click()
        close = page.get_by_role("button", name="Close details")
        expect(close).to_be_focused()
        if width >= 1024:
            assert first.evaluate("row => row.clientHeight < 200")
            assert first.evaluate("""row => {
                const cells = row.cells;
                return row.closest('table').parentElement.clientWidth < 600 ||
                    cells[1].getBoundingClientRect().y < cells[0].getBoundingClientRect().bottom &&
                    cells[0].getBoundingClientRect().y < cells[1].getBoundingClientRect().bottom;
            }""")
        else:
            expect(panel).to_be_hidden()
        close.press("Escape")
        expect(first.locator("[data-inspect]")).to_be_focused(timeout=1500)


def test_partial_retry_waits_for_initial_sources(authed_page: Page, seeded_server: str) -> None:
    page = authed_page
    stream: list[Route] = []
    page.route("**/htmx/issues/1/dc-search-results*", lambda r: stream.append(r))
    with page.expect_request("**/htmx/issues/1/dc-search-results*"):
        _open(page, seeded_server, _html(1, failure=True), stream=True)
    retry = page.get_by_role("button", name="Retry Atlas")
    expect(retry).to_be_disabled(timeout=1000)
    stream[0].fulfill(
        content_type="text/event-stream",
        body="data: " + json.dumps({"kind": "results", "html": _html()}) + "\n\n",
    )
    expect(retry).to_be_enabled()


def test_reduced_motion_opens_inspector_without_a_collapsed_title_frame(
    authed_page: Page, seeded_server: str
) -> None:
    page = authed_page
    page.emulate_media(reduced_motion="reduce")
    page.set_viewport_size({"width": 1440, "height": 900})
    _open(page, seeded_server, _html(3))
    title = page.locator("#panel-matches [data-inspect]").first
    expect(title).to_be_visible()
    assert title.evaluate("b => { b.click(); return b.clientWidth; }") > 100


def test_rejected_match_shows_the_rank_being_sorted(authed_page: Page, seeded_server: str) -> None:
    page = authed_page
    events = _open(page, seeded_server, _html(rejected=2))
    rejected = page.get_by_role("table", name="Rejected")
    first = rejected.locator("tbody tr").first
    match = rejected.locator("[data-local-sort=confidence]")
    match.click()
    expect(first.locator("td").first).to_contain_text("High", timeout=1000)
    match.click()
    expect(first.locator("td").first).to_contain_text("Low")
    expect(first).to_contain_text("Wrong publisher")
    assert len(events) == 1
