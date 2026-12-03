"""A GCD API hold must not prevent Add from the offline catalog or outlive recovery."""

import httpx
import pytest
from playwright.sync_api import expect

from pullbox.core.provider_cooldown import ProviderCooldown
from pullbox.providers.metadata import sources
from pullbox.providers.metadata.gcd_api_v2 import GcdApiV2Source
from pullbox.services.metadata_search_cache import MetadataSearchCache
from pullbox.ui import series_routes
from tests.api.test_gcd_local import gcd_dump
from tests.e2e.conftest import _running_live_server
from tests.e2e.test_gcd_api_settings import TOKEN, save
from tests.e2e.test_gcd_api_settings import gcd_flag as gcd_flag
from tests.e2e.test_gcd_api_settings import gcd_page as gcd_page
from tests.e2e.test_series_link_cooldown import provider_clock as provider_clock
from tests.unit.test_gcd_api_v2 import series_row

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def live_server(browser_name):
    with _running_live_server() as url:
        yield url


def test_add_from_other_source_during_gcd_hold_then_recognize_saved_series(
    gcd_page, seeded_server, tmp_path, monkeypatch, provider_clock
):
    page = gcd_page
    calls = []
    cooldown = ProviderCooldown()

    def upstream(request):
        assert request.url.host == "www.comics.org"
        assert request.headers["authorization"] == f"Token {TOKEN}"
        if request.url.path == "/api/v2/issues/":
            return httpx.Response(200, json={"count": 0, "next": None, "results": []})
        assert request.url.path == "/api/v2/series/"
        term = request.url.params.get("name")
        calls.append(term)
        if term is None:
            return httpx.Response(429, headers={"Retry-After": "75"})
        assert term == "Swamp Thing"
        row = {**series_row(2999), "name": term, "year_began": 1985}
        return httpx.Response(200, json={"count": 1, "next": None, "results": [row]})

    monkeypatch.setattr(
        sources,
        "GcdApiV2Source",
        lambda token: GcdApiV2Source(
            token, transport=httpx.MockTransport(upstream), cooldown=cooldown
        ),
    )

    class SearchCache(MetadataSearchCache):
        def __init__(self):
            super().__init__(clock=lambda: provider_clock.elapsed)

    monkeypatch.setattr(series_routes, "MetadataSearchCache", SearchCache)
    local = page.get_by_test_id("gcd-local-access")
    local.get_by_label("GCD SQLite database").fill(str(gcd_dump(tmp_path / "catalog.db")))
    local.get_by_role("button", name="Validate and enable GCD").click()
    expect(local.get_by_role("status")).to_contain_text("GCD is enabled")
    api = page.get_by_test_id("gcd-api-access")
    api.get_by_label("Enable GCD API v2", exact=True).check()
    api.get_by_label("GCD API token", exact=True).fill(TOKEN)
    save(page)
    page.get_by_role("button", name="Test GCD API v2", exact=True).click()
    expect(page.get_by_test_id("metadata-source-health").get_by_role("status")).to_contain_text(
        "Rate limited"
    )

    provider_clock.elapsed = 70
    scoped = f"{seeded_server}/series/add?q=Swamp+Thing&source=gcd_api_v2"
    page.goto(scoped)
    notice = page.get_by_test_id("add-series-source-outcomes")
    expect(notice).to_contain_text("GCD API: requests paused; try again in 5 seconds.")
    page.get_by_test_id("add-series-source-select").get_by_role("button").click()
    page.get_by_role("option", name="All enabled sources", exact=True).click()
    result = page.get_by_test_id("add-series-result-card")
    expect(result.get_by_text("GCD local", exact=True)).to_be_visible()
    expect(notice).to_contain_text("GCD API: requests paused")
    result.get_by_role("button", name="Add", exact=True).click()
    dialog = page.get_by_test_id("add-series-dialog")
    expect(dialog.locator(".add-series-modal-subtitle")).to_contain_text("3 issues")
    with page.expect_response("**/api/v1/series") as added:
        dialog.get_by_role("button", name="Add series", exact=True).click()
    assert added.value.status == 201, added.value.text()
    series_url = f"{seeded_server}/series/{added.value.json()['id']}"
    result.get_by_test_id("add-series-existing-title-link").click()
    expect(page).to_have_url(series_url)
    expect(page.get_by_test_id("series-detail-issues-summary")).to_contain_text("3 total")
    assert calls == [None]

    provider_clock.elapsed = 74
    page.goto(scoped)
    expect(notice).to_contain_text("GCD API: requests paused; try again in 1 second.", timeout=2500)
    assert calls == [None]
    provider_clock.elapsed = 75
    page.reload()
    expect(result.get_by_text("GCD API", exact=True)).to_be_visible()
    expect(notice).to_be_hidden()
    result.get_by_test_id("add-series-existing-title-link").click()
    expect(page).to_have_url(series_url)
    assert calls == [None, "Swamp Thing"]
