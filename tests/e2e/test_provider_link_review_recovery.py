"""Only a successfully reviewed match may be linked, even after provider failures."""

from collections import Counter

import httpx
import pytest
from playwright.sync_api import expect

from pullbox.core.provider_cooldown import ProviderCooldown
from pullbox.providers.metadata import sources
from tests.e2e.test_metron_settings import TOKEN, save_metron
from tests.e2e.test_series_link_cooldown import provider_clock as provider_clock
from tests.e2e.whats_new_upgrade import legacy_snapshot
from tests.e2e.whats_new_upgrade import seeded_server as seeded_server
from tests.e2e.whats_new_upgrade import upgraded_library as upgraded_library
from tests.unit.test_metron_source import envelope, issue_row, series_row, source

pytestmark = pytest.mark.e2e


def test_review_recovers_without_researching_or_linking_a_failed_match(
    authed_page, upgraded_library, monkeypatch, provider_clock
):
    page = authed_page
    url, (database, folder, original) = upgraded_library
    calls = Counter()
    series = dict(series_row(8), series="Legacy Series (2024)", name="Legacy Series", cv_id=2727)
    issue = dict(issue_row(81, "1"), image=None)
    series_detail = "/api/series/8/"
    issue_detail = "/api/issue/81/"

    def handle(request):
        path = request.url.path
        calls[path] += 1
        if path == series_detail and calls[path] == 1:
            return httpx.Response(429, headers={"Retry-After": "60"}, text="private diagnostic")
        if path == "/api/issue/80/":
            return httpx.Response(404, text="private diagnostic")
        payload = {
            "/api/series/": envelope([series]),
            series_detail: series,
            "/api/series/8/issue_list/": envelope([dict(issue, id=80, number="0"), issue]),
            issue_detail: issue,
        }[path]
        return httpx.Response(200, json=payload)

    cooldown = ProviderCooldown()
    monkeypatch.setattr(sources, "_metron", lambda _: source(handle, cooldown=cooldown))
    page.goto(f"{url}/settings?tab=metadata")
    settings = page.get_by_test_id("metron-access")
    settings.get_by_label("Enable Metron").check()
    settings.get_by_label("Metron API token", exact=True).fill(TOKEN)
    save_metron(page)

    def open_provider(kind, path, title):
        page.goto(url + path)
        card = page.get_by_test_id(f"{kind}-metadata-links")
        card.get_by_role("button", name="Link provider").click()
        dialog = page.get_by_role("dialog", name=title)
        dialog.locator(f"#{kind}-link-source-trigger").click()
        page.get_by_role("option", name="Metron", exact=True).click()
        return card, dialog

    card, dialog = open_provider("series", "/series/27", "Link metadata provider")
    dialog.get_by_role("button", name="Search provider").click()
    review = dialog.get_by_role("button", name="Review Legacy Series", exact=True)
    confirm = dialog.get_by_role("button", name="Link this series")
    for elapsed, remaining in [(0, "60 seconds"), (59, "1 second")]:
        provider_clock.elapsed = elapsed
        with page.expect_response("**/27/metadata-links/preview") as failed:
            review.click()
        assert failed.value.status == 409 and "private diagnostic" not in failed.value.text()
        expect(dialog.get_by_role("alert")).to_have_text(
            f"Metron: requests paused; try again in {remaining}. Select Review to retry this match."
        )
        expect(review).to_be_enabled()
        expect(confirm).to_be_hidden()
        assert calls[series_detail] == 1 and legacy_snapshot(database, folder) == original

    provider_clock.elapsed = 61
    review.click()
    expect(dialog.get_by_role("alert")).to_be_hidden()
    confirms = []
    endpoint = "/api/v1/series/27/metadata-links"
    page.on(
        "request",
        lambda req: (
            confirms.append(req.method) if req.url.endswith(endpoint + "/confirm") else None
        ),
    )
    page.route("**" + endpoint, lambda route: route.abort(), times=1)
    with page.expect_response("**" + endpoint + "/confirm") as saved:
        confirm.click()
    assert saved.value.ok
    expect(card).to_contain_text("Provider linked.")
    expect(card.get_by_role("alert")).to_contain_text("Could not load saved provider links.")
    retry = card.get_by_role("button", name="Retry loading links")
    expect(retry).to_be_focused()
    expect(card.get_by_role("button", name="Link provider")).to_be_disabled()
    retry.press("Enter")
    expect(card).to_contain_text("Metron 8")
    assert confirms == ["POST"]
    assert calls["/api/series/"] == 1 and calls[series_detail] == 2

    card, dialog = open_provider("issue", "/issues/37", "Link issue metadata provider")
    dialog.get_by_role("button", name="Browse provider issues").click()
    dialog.get_by_role("button", name="Review issue 0", exact=True).click()
    expect(dialog.get_by_role("alert")).to_contain_text(
        "could not find this issue. Choose another match"
    )
    confirm = dialog.get_by_role("button", name="Link this issue")
    expect(confirm).to_be_hidden()
    dialog.get_by_role("button", name="Review issue 1", exact=True).click()
    confirm.click()
    expect(card).to_contain_text("Metron 81")
    assert calls["/api/series/8/issue_list/"] == calls[issue_detail] == calls["/api/issue/80/"] == 1
    assert legacy_snapshot(database, folder) == original
