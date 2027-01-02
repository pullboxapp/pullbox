"""Load the local sorter only in the dedicated Issue Search workspace."""

import json
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.issue_search_batch import batch_html, release

pytestmark = pytest.mark.e2e


def test_only_issue_search_loads_the_local_sorter_and_keeps_grabs_bound_to_rows(
    authed_page: Page, seeded_server: str
) -> None:
    page = authed_page
    paths: list[str] = []
    page.on("request", lambda request: paths.append(urlsplit(request.url).path))
    page.goto(f"{seeded_server}/library")
    page.get_by_role("link", name="Size, sort descending").click()
    expect(page.locator("th[aria-sort=descending]")).to_have_text("Size")
    expect(page.locator("[data-local-sort]")).to_have_count(0)

    assert "/static/js/table-sort.js" not in paths
    page.goto(f"{seeded_server}/issues/1")
    expect(page.get_by_test_id("issue-search-modal")).to_have_count(0)
    assert "/static/js/table-sort.js" not in paths

    results = batch_html(
        release(),
        release(source="Second", size=1536),
        release(source="Rejected", size=2048, title="Saga 001.cbz", rejected=True),
    )
    page.route(
        "**/htmx/issues/1/search-results*",
        lambda route: route.fulfill(content_type="text/html", body=results),
    )
    page.route(
        "**/htmx/issues/1/dc-search-status*", lambda route: route.fulfill(json={"available": False})
    )
    page.get_by_test_id("issue-action-manual-search").click()
    search = page.get_by_test_id("issue-search-page")
    matches = search.get_by_role("table", name="Matches")
    rows = matches.locator("tbody tr")
    expect(rows).to_have_count(2)
    expect(rows.first).to_contain_text("First")
    matches.get_by_role("button", name="Size, sort descending").click()
    expect(rows.first).to_contain_text("Second")
    grab = rows.first.get_by_role("button", name="Grab", exact=True)
    data = json.loads(grab.get_attribute("data-release-action") or "{}")
    assert data["result"]["download_url"] == "https://example.invalid/Second"
    search.get_by_role("tab", name="Rejected").click()
    review = search.get_by_role("table", name="Rejected").get_by_role(
        "button", name="Review", exact=True
    )
    data = json.loads(review.get_attribute("data-release-action") or "{}")
    assert data["result"]["download_url"] == "https://example.invalid/Rejected"
    assert data["review"]["confirmText"] == "Grab anyway"
    assert paths.count("/static/js/table-sort.js") == 1
    assert paths.count("/htmx/issues/1/search-results") == 1
    assert not any(path.endswith("/grab") for path in paths)
