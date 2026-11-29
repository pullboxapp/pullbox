"""A manual provider link can recover from throttling without losing the draft."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from playwright.sync_api import expect

from pullbox.core import provider_cooldown
from pullbox.providers.metadata import sources
from pullbox.services import metadata_account_admission
from tests.api.test_gcd_local import gcd_dump
from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.test_metron_settings import TOKEN, save_metron
from tests.e2e.whats_new_upgrade import legacy_snapshot
from tests.e2e.whats_new_upgrade import seeded_server as seeded_server
from tests.e2e.whats_new_upgrade import upgraded_library as upgraded_library
from tests.unit.test_metron_source import envelope, series_row, source

pytestmark = pytest.mark.e2e


@pytest.fixture
def provider_clock(monkeypatch):
    started = datetime.now(UTC)
    clock = SimpleNamespace(elapsed=0)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (started + timedelta(seconds=clock.elapsed)).astimezone(tz)

    monkeypatch.setattr(metadata_account_admission, "datetime", Clock)
    monkeypatch.setattr(
        provider_cooldown, "time", SimpleNamespace(monotonic=lambda: 1000 + clock.elapsed)
    )
    return clock


def test_empty_then_rate_limited_link_search_recovers_with_draft_intact(
    authed_page, upgraded_library, monkeypatch, tmp_path, provider_clock
):
    page = authed_page
    url, (database, folder, original) = upgraded_library
    calls = []
    query = "Swamp Thing"
    replies = iter(
        [
            httpx.Response(200, json=envelope([])),
            httpx.Response(429, headers={"Retry-After": "60"}, text="private upstream diagnostic"),
            httpx.Response(200, json=envelope([{**series_row(8), "series": f"{query} (2024)"}])),
        ]
    )

    def handle(request):
        assert request.url.path == "/api/series/"
        calls.append(request.url.params["name"])
        return next(replies)

    cooldown = provider_cooldown.ProviderCooldown()
    monkeypatch.setattr(sources, "_metron", lambda _: source(handle, cooldown=cooldown))
    page.goto(f"{url}/settings?tab=metadata")
    gcd = page.get_by_test_id("gcd-local-access")
    gcd.get_by_label("GCD SQLite database").fill(str(gcd_dump(tmp_path / "gcd.db")))
    gcd.get_by_role("button", name="Validate and enable GCD").click()
    expect(gcd.get_by_role("status")).to_contain_text("GCD is enabled")
    settings = page.get_by_test_id("metron-access")
    settings.get_by_label("Enable Metron").check()
    settings.get_by_label("Metron API token", exact=True).fill(TOKEN)
    save_metron(page)

    page.goto(f"{url}/series/27")
    card = page.get_by_test_id("series-metadata-links")
    card.get_by_role("button", name="Link provider").click()
    dialog = page.get_by_role("dialog", name="Link metadata provider")

    def select_provider(label):
        dialog.locator("#series-link-source-trigger").click()
        page.get_by_role("option", name=label, exact=True).click()

    select_provider("Metron")
    title = dialog.get_by_label("Series title")
    title.fill(query)
    button = dialog.get_by_role("button", name="Search provider")
    empty = dialog.get_by_text("No matches found.", exact=False)
    alert = dialog.get_by_role("alert")
    button.click()
    expect(empty).to_be_visible()

    def search():
        with page.expect_response("**/api/v1/metadata/search") as result:
            button.click()
        assert result.value.ok
        assert "private upstream diagnostic" not in result.value.text()
        return result.value.json()["sources"][0]

    for remaining in (60, 1):
        provider_clock.elapsed = 60 - remaining
        outcome = search()
        assert outcome["status"] == "rate_limited" and outcome["retry_after_seconds"] == remaining
        unit = "second" if remaining == 1 else "seconds"
        expect(alert).to_have_text(f"Metron: requests paused; try again in {remaining} {unit}.")
        expect(empty).to_be_hidden()
        expect(title).to_have_value(query)
        expect(dialog.locator("#series-link-source-trigger")).to_contain_text("Metron")
        assert calls == [query, query]  # An early manual retry must not contact Metron again.

    assert_no_axe_violations(
        page, name="series-link-retry", include=['[aria-labelledby="series-link-title"]']
    )
    dialog.press("Escape")
    card.get_by_role("button", name="Link provider").click()
    expect(title).to_have_value(query)
    expect(empty).to_be_hidden()
    select_provider("GCD Local")
    assert search()["source"] == "gcd_local"
    expect(dialog.get_by_role("button", name=f"Review {query}", exact=True)).to_be_enabled()
    expect(alert).to_be_hidden()
    assert calls == [query, query]
    select_provider("Metron")
    provider_clock.elapsed = 61
    assert search()["status"] == "ok"
    expect(dialog.get_by_role("button", name=f"Review {query}", exact=True)).to_be_enabled()
    expect(alert).to_be_hidden()
    expect(title).to_have_value(query)
    dialog.press("Escape")
    expect(card).not_to_contain_text("Metron 8")
    assert calls == [query] * 3 and legacy_snapshot(database, folder) == original
