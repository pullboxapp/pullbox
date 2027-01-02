"""SH-4 runs the real component inside the authenticated shell, with no search endpoint."""

from dataclasses import replace
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Locator, Page, expect

from tests.fixtures import issue_search
from tests.fixtures.issue_search import render_fixture

pytestmark = pytest.mark.e2e

LARGEST = [
    "nova:02",
    "relay:08",
    "harbor:12",
    "beacon:09",
    "nova:04",
    "kite:01",
    "relay:03",
    "beacon:07",
    "nova:11",
    "relay:13",
    "harbor:01",
    "kite:06",
    "harbor:05",
    "kite:10",
]
SMALLEST = [
    "kite:06",
    "harbor:01",
    "relay:13",
    "nova:11",
    "beacon:07",
    "kite:01",
    "relay:03",
    "nova:04",
    "beacon:09",
    "harbor:12",
    "relay:08",
    "nova:02",
    "harbor:05",
    "kite:10",
]
BY_SOURCE = [
    "beacon:21",
    "beacon:22",
    "harbor:21",
    "harbor:22",
    "kite:03",
    "kite:21",
    "nova:21",
    "nova:22",
    "relay:01",
    "relay:21",
    "relay:22",
    "relay:23",
]


def _mount(page: Page) -> None:
    page.locator("#content").evaluate(
        "(root, html) => root.replaceChildren(document.createRange().createContextualFragment(html))",
        render_fixture(),
    )
    expect(page.locator("[data-issue-fixture][data-ready]")).to_be_visible()


def _ids(table: Locator) -> list[str]:
    return table.locator("tbody tr").evaluate_all("rows => rows.map(r => r.dataset.rowKey)")


def test_only_the_initiating_table_sorts(authed_page: Page, seeded_server: str) -> None:
    page = authed_page
    modules = []
    page.on(
        "request",
        lambda r: (
            modules.append(r.url) if urlsplit(r.url).path == "/static/js/table-sort.js" else None
        ),
    )
    page.goto(f"{seeded_server}/library")
    expect(page.get_by_test_id("library-browser-table")).to_be_visible()
    assert not modules
    _mount(page)
    assert len(modules) == 1
    matches = page.get_by_role("table", name="Matches")
    rejected = page.get_by_role("table", name="Rejected", include_hidden=True)
    expect(matches).to_be_visible()
    expect(rejected).to_be_hidden()
    for table in (matches, rejected):
        expect(table.locator("th[aria-sort]")).to_have_count(0)
        expect(table.locator("thead button")).to_have_count(5)
    original = _ids(rejected)
    assert original
    assert _ids(matches)[:3] == ["kite:01", "harbor:01", "nova:02"]
    matches.get_by_role("button", name="Size, sort descending").press("Space")
    assert _ids(matches)[0] == "nova:02"
    assert _ids(rejected) == original
    expect(rejected.locator("th[aria-sort]")).to_have_count(0)
    expect(matches.locator("th[aria-sort=descending]")).to_have_text("Size")
    expect(matches.get_by_role("button", name="Size, sort ascending")).to_be_focused()


@pytest.fixture
def snapshot(authed_page: Page, seeded_server: str):
    page = authed_page
    page.goto(f"{seeded_server}/library")
    expect(page.get_by_test_id("library-browser-table")).to_be_visible()
    _mount(page)
    requests = []
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("request", lambda req: requests.append((req.method, urlsplit(req.url)[:3])))
    url = page.url
    history = page.evaluate("history.length")
    yield page
    assert page.url == url
    assert page.evaluate("history.length") == history
    assert not errors
    # The authenticated shell keeps polling while the fixture occupies the content area.
    shell_reads = (
        "/api/v1/activity",
        "/api/v1/system/usage-stats",
        "/health/badge",
        "/htmx/intervention/count",
    )
    assert set(requests) <= {("GET", urlsplit(seeded_server + path)[:3]) for path in shell_reads}


def test_relevance_breaks_ties_after_changing_columns(
    snapshot: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    titles = ["zebra", "Alpha", "alpha", "Bravo", "Édition", "édition", "O'Brien <sample>"]
    sizes = [1536, 0, None, 1536, 512, 1535, None]
    records = tuple(
        replace(issue_search.MATCHES[0], key=key, title=title, size=size)
        for key, title, size in zip("ABCDEFG", titles, sizes, strict=True)
    )
    monkeypatch.setattr(issue_search, "MATCHES", records)
    _mount(snapshot)
    table = snapshot.get_by_role("table", name="Matches")
    size = table.locator('[data-local-sort="size"]')
    icon = size.locator("path")
    inactive = icon.get_attribute("d")
    size.click()
    assert _ids(table) == list("ADFEBCG")
    assert icon.get_attribute("d") != inactive
    expect(table.get_by_text("1.5 KiB")).to_have_count(3)
    size.click()
    assert _ids(table) == list("BEFADCG")
    table.get_by_role("button", name="Release, sort ascending").click()
    assert _ids(table) == list("BCDGAEF")
    expect(table.get_by_text("O'Brien <sample>")).to_be_visible()
    expect(table.locator("th[aria-sort]")).to_have_count(1)
    expect(size).to_have_accessible_name("Size, sort descending")
    assert icon.get_attribute("d") == inactive
    size.click()
    assert _ids(table) == list("ADFEBCG")


def test_each_panel_keeps_its_full_order_and_scroll(snapshot: Page) -> None:
    page = snapshot
    matches = page.get_by_role("table", name="Matches")
    rejected = page.get_by_role("table", name="Rejected")
    panel = page.get_by_role("tabpanel")
    size = matches.get_by_role("button", name="Size, sort descending")
    panel.evaluate("p => p.scrollTop = 112")
    assert panel.evaluate("p => p.scrollTop") == 112
    size.click()
    assert _ids(matches) == LARGEST
    matches.get_by_role("button", name="Size, sort ascending").press("Enter")
    assert _ids(matches) == SMALLEST
    assert panel.evaluate("p => p.scrollTop") == 112
    page.get_by_role("tab", name="Rejected").click()
    expect(rejected.locator("th[aria-sort]")).to_have_count(0)
    panel.evaluate("p => p.scrollTop = 76")
    rejected.get_by_role("button", name="Source, sort ascending").click()
    assert _ids(rejected) == BY_SOURCE
    page.get_by_role("tab", name="Matches").click()
    assert _ids(matches) == SMALLEST
    expect(matches.locator("th[aria-sort=ascending]")).to_have_text("Size")
    assert panel.evaluate("p => p.scrollTop") == 112
    page.get_by_role("tab", name="Matches").press("ArrowRight")
    expect(page.get_by_role("tab", name="Rejected")).to_be_focused()
    expect(rejected.locator("th[aria-sort=ascending]")).to_have_text("Source")
    assert _ids(rejected) == BY_SOURCE
    assert panel.evaluate("p => p.scrollTop") == 76


def test_replacing_and_reopening_does_not_stack_sort_handlers(snapshot: Page) -> None:
    page = snapshot
    for _ in range(2):
        _mount(page)
        matches = page.get_by_role("table", name="Matches")
        expect(matches.locator("th[aria-sort]")).to_have_count(0)
        awaitable = """async table => {
            const url = performance.getEntriesByType("resource").find(r => r.name.includes("/table-sort.js?")).name;
            (await import(url)).mountLocalSort(table);
        }"""
        matches.evaluate(awaitable)
        matches.get_by_role("button", name="Size, sort descending").click()
        assert matches.locator("th[aria-sort]").get_attribute("aria-sort") == "descending"
        assert _ids(matches) == LARGEST


def test_confidence_and_actions_follow_original_releases(snapshot: Page) -> None:
    page = snapshot
    matches = page.get_by_role("table", name="Matches")
    first = matches.locator('tr[data-row-key="kite:01"]')
    second = matches.locator('tr[data-row-key="harbor:01"]')
    expect(first).to_contain_text("Night Signal 012.cbz")
    expect(second).to_contain_text("Night Signal 012.cbz")
    expect(first).to_contain_text("78")
    expect(second).to_contain_text("98")
    matches.get_by_role("button", name="Match, sort descending").click()
    assert _ids(matches) == [
        "kite:01",
        "nova:02",
        "beacon:07",
        "relay:08",
        "relay:13",
        "harbor:01",
        "relay:03",
        "nova:04",
        "kite:10",
        "nova:11",
        "harbor:05",
        "beacon:09",
        "harbor:12",
        "kite:06",
    ]
    matches.get_by_role("button", name="Match, sort ascending").click()
    assert _ids(matches)[-6:] == [
        "kite:01",
        "nova:02",
        "beacon:07",
        "relay:08",
        "relay:13",
        "kite:06",
    ]
    expect(matches.get_by_role("columnheader", name="Quality").get_by_role("button")).to_have_count(
        0
    )
    expect(matches.locator('[data-row-key="kite:06"] button')).to_have_text("Details")
    matches.get_by_role("button", name="Source, sort ascending").click()
    output = page.locator("[data-issue-fixture] output")
    for row, label, key in [(second, "Review", "harbor:01"), (first, "Grab", "kite:01")]:
        row.get_by_role("button", name=label).click()
        expect(output).to_have_attribute("data-target", key)
        expect(output).to_contain_text(label)
    page.get_by_role("tab", name="Rejected").click()
    rejected = page.get_by_role("table", name="Rejected")
    expect(output).not_to_have_attribute("data-target", "kite:01", timeout=1000)
    rejected.get_by_role("button", name="Size, sort descending").click()
    expect(rejected.locator("tbody button")).to_have_text(["Details"] * 12)
    rejected.locator('[data-row-key="relay:01"] button').click()
    expect(output).to_have_attribute("data-target", "relay:01")
    expect(output).to_contain_text("Wrong issue number")
    page.get_by_role("tab", name="Matches").click()
    expect(output).to_have_attribute("data-target", "kite:01")
    expect(matches.locator("tr[data-selected]")).to_have_attribute("data-row-key", "kite:01")


def test_show_new_reconciles_only_verified_ids_and_preserves_context(snapshot: Page) -> None:
    page = snapshot
    host = page.locator("[data-issue-fixture]")
    assert "Partial results" in host.inner_text()
    matches = page.get_by_role("table", name="Matches")
    rejected = page.get_by_role("table", name="Rejected")
    panel = page.get_by_role("tabpanel")
    page.get_by_role("tab", name="Rejected").click()
    rejected.get_by_role("button", name="Source, sort ascending").click()
    panel.evaluate("p => p.scrollTop = 76")
    assert _ids(rejected) == BY_SOURCE
    page.get_by_role("tab", name="Matches").click()
    matches.get_by_role("button", name="Size, sort descending").click()
    original = matches.locator('[data-row-key="kite:01"] button')
    original.click()
    panel.evaluate("p => p.scrollTop = 112")
    assert _ids(matches) == LARGEST
    show = host.get_by_role("button", name="Show 2 new")
    show.press("Enter")
    expect(show).to_be_hidden()
    expect(page.get_by_role("tab", name="Matches")).to_be_focused()
    assert _ids(matches) == ["nova:01", *LARGEST]
    expect(matches.locator("th[aria-sort=descending]")).to_have_text("Size")
    expect(matches.locator("tr[data-selected]")).to_have_attribute("data-row-key", "kite:01")
    expect(host.locator("output")).to_have_attribute("data-target", "kite:01")
    assert panel.evaluate("p => p.scrollTop") == 112
    page.get_by_role("tab", name="Rejected").click()
    assert _ids(rejected) == [*BY_SOURCE[:2], "beacon:23", *BY_SOURCE[2:]]
    assert panel.evaluate("p => p.scrollTop") == 76
    expect(rejected.locator("tbody button")).to_have_text(["Details"] * 13)
    page.get_by_role("tab", name="Matches").click()
    expect(matches.get_by_text("Night Signal 012.cbz", exact=True)).to_have_count(3)
    matches.locator('[data-row-key="nova:01"] button').click()
    expect(host.locator("output")).to_have_attribute("data-target", "nova:01")
    matches.get_by_role("button", name="Size, sort ascending").click()
    assert _ids(matches) == [*SMALLEST[:-2], "nova:01", *SMALLEST[-2:]]
    expect(matches.locator("tr[data-selected]")).to_have_attribute("data-row-key", "nova:01")
    expect(host.get_by_text("Partial results", exact=True)).to_be_visible()
