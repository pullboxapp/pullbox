"""Local Add results stay actionable while another source is still searching."""

import asyncio
import sqlite3
from contextlib import closing
from threading import Event

import httpx
import pytest
from playwright.sync_api import expect

from pullbox.providers.metadata import sources
from tests.api.test_gcd_local import gcd_dump
from tests.e2e.conftest import _running_live_server
from tests.e2e.test_metron_settings import TOKEN, save_metron
from tests.unit.test_metron_source import envelope, series_row, source

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def live_server(browser_name):
    with _running_live_server() as url:
        yield url


class DelayedMetron:
    def __init__(self):
        self.title = ""
        self.started, self.release, self.returned = Event(), Event(), Event()
        self.calls = []

    async def respond(self, request):
        if request.url.path == "/api/issue/":
            return httpx.Response(200, json=envelope([]))
        assert request.url.path == "/api/series/"
        query = request.url.params["name"]
        self.calls.append(query)
        if query != self.title:
            return httpx.Response(200, json=envelope([]))
        self.started.set()
        assert await asyncio.to_thread(self.release.wait, 8)
        self.returned.set()
        row = {**series_row(2999), "series": f"{query} (2024)", "cv_id": None, "gcd_id": None}
        return httpx.Response(200, json=envelope([row]))


@pytest.fixture
def metron(authed_page, seeded_server, tmp_path, monkeypatch):
    page = authed_page
    delayed = DelayedMetron()
    monkeypatch.setattr(sources, "_metron", lambda _: source(delayed.respond))

    # A visible result can request its optional cover after the delayed search returns.
    def thumbnail(route):
        assert route.request.headers.get("x-pullbox-thumbnail") == "1"
        assert route.request.post_data_json["external_id"] == "2999"
        route.fulfill(json={"status": "ok", "series_cover_url": None})

    page.route("**/api/v1/metadata/series/issues", thumbnail)
    page.goto(seeded_server + "/settings?tab=metadata")
    settings = page.get_by_test_id("metron-access")
    settings.get_by_label("Enable Metron").check()
    settings.get_by_label("Metron API token", exact=True).fill(f"{TOKEN}-{tmp_path.name}")
    save_metron(page)
    catalog = gcd_dump(tmp_path / "catalog.db")
    with closing(sqlite3.connect(catalog)) as db, db:
        for series_id, issue_id, title in [(4004, 71, "Night Flight"), (4005, 72, "It")]:
            db.execute(
                "INSERT INTO gcd_series VALUES (?,?,?,1985,NULL,1,1,1,0,0,1,'')",
                (series_id, title, title),
            )
            db.execute(
                "INSERT INTO gcd_issue VALUES (?,?,'1','First',1,0,NULL,'','','',32)",
                (issue_id, series_id),
            )
    gcd = page.get_by_test_id("gcd-local-access")
    gcd.get_by_label("GCD SQLite database", exact=True).fill(str(catalog))
    with page.expect_response("**/api/v1/metadata/sources/gcd_local") as saved:
        gcd.get_by_role("button", name="Validate and enable GCD").click()
    assert saved.value.ok
    expect(gcd.get_by_role("status")).to_contain_text("GCD is enabled")
    try:
        yield delayed
    finally:
        delayed.release.set()


def local_matches(page, metron):
    assert metron.started.wait(4)
    interim = page.get_by_test_id("add-series-local-matches")
    expect(interim).to_be_visible(timeout=2500)
    expect(interim).to_contain_text(f"{metron.title} (1985)")
    expect(interim.get_by_role("status")).to_contain_text("still searching")
    expect(page.get_by_test_id("add-series-gauges")).to_be_hidden()
    expect(page.get_by_test_id("add-series-footer-dock")).to_be_hidden()
    return interim


def open_local_preview(page, metron):
    interim = local_matches(page, metron)
    with page.expect_response("**/api/v1/metadata/series/preview") as preview:
        interim.get_by_role("button", name="Add", exact=True).click()
    assert preview.value.json()["source"] == "gcd_local"
    dialog = page.get_by_test_id("add-series-dialog")
    expect(dialog.get_by_role("button", name="Add series", exact=True)).to_be_enabled()
    return dialog


@pytest.mark.parametrize(
    ("title", "full", "issue_summary"),
    [("Swamp Thing", False, "3 issues"), ("It", True, "1 issue")],
)
def test_open_local_match_before_remote_returns(
    authed_page, seeded_server, metron, title, full, issue_summary
):
    page = authed_page
    page.goto(seeded_server + "/series/add")
    query = page.get_by_test_id("add-series-search-input")
    metron.title = title
    query.fill(title)
    if full:
        query.press("Enter")
    dialog = open_local_preview(page, metron)
    metron.release.set()
    results = page.get_by_test_id("add-series-results-list")
    expect(results.get_by_test_id("add-series-result-card")).to_have_count(2)
    expect(dialog.get_by_role("heading")).to_have_text(f"{title} (1985)")
    expect(dialog.locator(".add-series-modal-subtitle")).to_contain_text(issue_summary)
    dialog.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.get_by_test_id("add-series-local-matches")).to_be_hidden()
    expect(page.get_by_test_id("add-series-footer-dock")).to_contain_text(
        "Full search" if full else "Preview"
    )
    assert metron.calls == [title]


def test_add_from_full_search_link_before_remote_returns(authed_page, seeded_server, metron):
    page = authed_page
    page.goto(seeded_server + "/series/add")
    page.get_by_test_id("add-series-search-input").fill(" Night Flight ")
    link = page.get_by_test_id("add-series-full-search-button")
    expect(link).to_be_visible()
    metron.title = "Night Flight"
    link.click()
    dialog = open_local_preview(page, metron)
    with page.expect_response("**/api/v1/series") as saved:
        dialog.get_by_role("button", name="Add series", exact=True).click()
    assert saved.value.status == 201, saved.value.text()
    assert saved.value.request.post_data_json["external_id"] == "4004"
    assert saved.value.request.post_data_json["source"] == "gcd_local"
    assert not metron.returned.is_set()
    metron.release.set()
    results = page.get_by_test_id("add-series-results-list")
    owned = results.get_by_test_id("add-series-existing-title-link")
    expect(owned).to_have_attribute("href", f"/series/{saved.value.json()['id']}")
    expect(owned).to_have_text("Night Flight (1985)")
    expect(results.get_by_role("button", name="Add", exact=True)).to_have_attribute(
        "data-series-source", "metron_api"
    )
    expect(page.get_by_test_id("add-series-footer-dock")).to_contain_text("Full search")
    assert metron.calls == [
        "Night Flight",
        "Night Flight",
    ]  # One typed preview and one full search.


def test_editing_query_cancels_obsolete_preview(authed_page, seeded_server, metron):
    page = authed_page
    page.goto(seeded_server + "/series/add")
    query = page.get_by_test_id("add-series-search-input")
    metron.title = "Swamp Thing"
    query.fill(metron.title)
    interim = local_matches(page, metron)
    # Observe at the end of this input event, before the debounced submission.
    page.evaluate("""() => {
      const form = document.querySelector('#add-series-search-form');
      form.addEventListener('input', () => {
        window.oldRequestActive = document.querySelector('#add-series-results-loading')
          .classList.contains('htmx-request');
      }, {once: true});
    }""")
    query.fill("Other series")
    assert not page.evaluate("window.oldRequestActive")
    expect(interim.get_by_text("Swamp Thing (1985)", exact=True)).to_have_count(0)
    expect(page.get_by_test_id("add-series-results-list")).to_contain_text("Other series (2001)")
    metron.release.set()
    assert metron.returned.wait(4)
    expect(page.get_by_test_id("add-series-results")).not_to_contain_text("Swamp Thing")
    assert metron.calls == ["Swamp Thing", "Other series"]


def test_remote_only_full_search_does_not_request_local_results(authed_page, seeded_server, metron):
    page = authed_page
    page.goto(seeded_server + "/series/add?source=metron_api")
    page.clock.install()
    requests = []
    page.on("request", lambda r: requests.append(r.url))
    metron.title = "Swamp Thing"
    query = page.get_by_test_id("add-series-search-input")
    query.fill(metron.title)
    query.press("Enter")
    assert metron.started.wait(4)
    page.clock.fast_forward(1000)
    expect(page.get_by_test_id("add-series-local-matches")).to_be_hidden()
    metron.release.set()
    expect(page.get_by_test_id("add-series-results-list")).to_contain_text("Swamp Thing (2024)")
    assert not any("/htmx/series/local-preview?" in url for url in requests)
