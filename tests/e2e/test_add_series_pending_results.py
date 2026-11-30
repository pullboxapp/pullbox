"""A local Add candidate stays usable while another source is still searching."""

import asyncio
from threading import Event

import httpx
import pytest
from playwright.sync_api import expect

from pullbox.providers.metadata import sources
from tests.api.test_gcd_local import gcd_dump
from tests.e2e.test_metron_settings import TOKEN, save_metron
from tests.unit.test_metron_source import envelope, series_row, source

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("action", ["open", "change"])
def test_pending_remote_search(authed_page, seeded_server, tmp_path, monkeypatch, action):
    page = authed_page
    started, release, returned = Event(), Event(), Event()
    calls = []

    async def upstream(request):
        if request.url.path == "/api/issue/":
            return httpx.Response(200, json=envelope([]))
        assert request.url.path == "/api/series/"
        query = request.url.params["name"]
        calls.append(query)
        if query == "Swamp Thing":
            started.set()
            assert await asyncio.to_thread(release.wait, 8)
            returned.set()
            row = {
                **series_row(2999),
                "series": "Swamp Thing (2024)",
                "cv_id": None,
                "gcd_id": None,
            }
            return httpx.Response(200, json=envelope([row]))
        return httpx.Response(200, json=envelope([]))

    monkeypatch.setattr(sources, "_metron", lambda _: source(upstream))
    page.goto(seeded_server + "/settings?tab=metadata")
    metron = page.get_by_test_id("metron-access")
    metron.get_by_label("Enable Metron").check()
    metron.get_by_label("Metron API token", exact=True).fill(f"{TOKEN}-{tmp_path.name}")
    save_metron(page)
    gcd = page.get_by_test_id("gcd-local-access")
    gcd.get_by_label("GCD SQLite database", exact=True).fill(str(gcd_dump(tmp_path / "catalog.db")))
    with page.expect_response("**/api/v1/metadata/sources/gcd_local") as saved:
        gcd.get_by_role("button", name="Validate and enable GCD").click()
    assert saved.value.ok
    expect(gcd.get_by_role("status")).to_contain_text("GCD is enabled")
    page.goto(seeded_server + "/series/add")
    query = page.get_by_test_id("add-series-search-input")
    with page.expect_request(lambda r: "/series/add?" in r.url and "search_mode=preview" in r.url):
        query.fill("Swamp Thing")
    try:
        assert started.wait(4), (calls, page.get_by_test_id("add-series-results").inner_text())
        interim = page.get_by_test_id("add-series-local-matches")
        expect(interim).to_contain_text("Swamp Thing (1985)", timeout=2500)
        expect(interim.get_by_role("status")).to_contain_text("still searching")
        expect(page.get_by_test_id("add-series-gauges")).to_be_hidden()
        expect(page.get_by_test_id("add-series-footer-dock")).to_be_hidden()
        if action == "open":
            with page.expect_response("**/api/v1/metadata/series/preview") as preview:
                interim.get_by_role("button", name="Add", exact=True).click()
            assert preview.value.json()["source"] == "gcd_local"
            dialog = page.get_by_test_id("add-series-dialog")
            expect(dialog.get_by_role("button", name="Add series", exact=True)).to_be_enabled()
            release.set()
            expect(
                page.get_by_test_id("add-series-results-list").get_by_test_id(
                    "add-series-result-card"
                )
            ).to_have_count(2)
            expect(dialog.get_by_role("heading")).to_have_text("Swamp Thing (1985)")
            expect(dialog.locator(".add-series-modal-subtitle")).to_contain_text("3 issues")
            dialog.get_by_role("button", name="Cancel", exact=True).click()
            expect(interim).to_be_hidden()
            assert calls == ["Swamp Thing"]
        else:
            # Record the old request's state at the end of this input event, before
            # the debounced submission can replace it.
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
            expect(page.get_by_test_id("add-series-results-list")).to_contain_text(
                "Other series (2001)"
            )
            release.set()
            assert returned.wait(4)
            expect(page.get_by_test_id("add-series-results")).not_to_contain_text("Swamp Thing")
            assert calls == ["Swamp Thing", "Other series"]
    finally:
        release.set()
