"""Flagged GCD access uses real policy saves; provider traffic stays offline."""

import re

import httpx
import pytest
from playwright.sync_api import expect

import pullbox
from pullbox.config import PullboxSettings, get_settings
from pullbox.core.provider_cooldown import ProviderCooldown
from pullbox.providers.metadata.gcd_api_v2 import GcdApiV2Source
from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.pages.settings import SettingsPage
from tests.unit.test_gcd_api_v2 import series_row

pytestmark = pytest.mark.e2e
TOKEN = "synthetic-browser-gcd-token"


@pytest.fixture
def gcd_wire_responses():
    return {}


@pytest.fixture
def sign_in_wire(monkeypatch, gcd_wire_responses):
    from pullbox.providers.metadata import gcd_api_v2, sources

    original = gcd_api_v2.exchange_gcd_token
    calls = []

    def handler(request):
        calls.append(request.method)
        if request.method in gcd_wire_responses:
            return gcd_wire_responses[request.method]
        if request.method == "POST":
            assert request.url == "https://www.comics.org/api/v2/auth/token/"
            return httpx.Response(200, json={"token": TOKEN})
        assert request.headers["authorization"] == f"Token {TOKEN}"
        return httpx.Response(200, json={"count": 1, "next": None, "results": [series_row()]})

    async def exchange(*args):
        return await original(
            *args, transport=httpx.MockTransport(handler), cooldown=ProviderCooldown()
        )

    monkeypatch.setattr(gcd_api_v2, "exchange_gcd_token", exchange)
    monkeypatch.setattr(
        sources,
        "GcdApiV2Source",
        lambda token: GcdApiV2Source(
            token, transport=httpx.MockTransport(handler), cooldown=ProviderCooldown()
        ),
    )
    return calls


def fill_sign_in(card):
    card.get_by_text("Sign in with GCD instead", exact=True).click()
    username = card.get_by_label("GCD username", exact=True)
    expect(username).to_be_enabled()
    username.fill("synthetic-browser-account")
    card.get_by_label("GCD password", exact=True).fill("synthetic-browser-password")


@pytest.mark.parametrize("action", ["sign-in", "save"])
def test_production_form_never_falls_back_to_beta_routes(gcd_page, action):
    page = gcd_page
    card = page.get_by_test_id("gcd-api-access")
    paths = []

    def old_server(route):
        paths.append(httpx.URL(route.request.url).path)
        route.fulfill(status=404, json={"detail": "Not found"})

    page.route(re.compile(r"/sources/gcd_api_v2(?:/.*)?$"), old_server)
    if action == "sign-in":
        fill_sign_in(card)
        card.get_by_role("button", name="Sign in and enable GCD").click()
    else:
        card.get_by_label("GCD API token", exact=True).fill(TOKEN)
        card.get_by_role("button", name="Test token").click()
    expect(card.get_by_role("alert")).to_contain_text("reload Metadata settings", timeout=3000)
    expected = "/api/v1/metadata/sources/gcd_api_v2/production"
    assert paths == [expected + ("/sign-in" if action == "sign-in" else "/test-token")]


def test_gcd_sign_in_clears_credentials_immediately_and_retains_button(gcd_page):
    page = gcd_page
    card = page.get_by_test_id("gcd-api-access")
    card.get_by_text("Sign in with GCD instead", exact=True).click()
    username = card.get_by_label("GCD username", exact=True)
    password = card.get_by_label("GCD password", exact=True)
    username.fill("synthetic-browser-account")
    password.fill("synthetic-browser-password")
    page.evaluate("""() => {
      const fetch = window.fetch.bind(window);
      window.fetch = (url, options) => url.endsWith('/gcd_api_v2/production/sign-in')
        ? new Promise(() => {}) : fetch(url, options);
    }""")
    button = card.get_by_role("button", name="Sign in and enable GCD", exact=True)
    button.evaluate("node => { node.retained = true; }")
    button.click()
    expect(username).to_have_value("")
    expect(password).to_have_value("")
    expect(button).to_be_disabled()
    assert button.evaluate("node => node.retained")


@pytest.mark.parametrize("enable_first", [False, True])
def test_gcd_sign_in_saves_a_verified_token_and_preserves_a_priority_draft(
    gcd_page, sign_in_wire, enable_first
):
    page = gcd_page
    card = page.get_by_test_id("gcd-api-access")
    order = page.get_by_test_id("metadata-order-global")
    order.locator('[data-order-direction="down"]').first.click()
    draft = order.locator("[data-source-label]").all_text_contents()
    if enable_first:
        card.get_by_label("Enable GCD API", exact=True).check()
        card.get_by_role("button", name="Save token", exact=True).click()
    fill_sign_in(card)
    if enable_first:
        expect(card.get_by_role("alert")).to_contain_text("Sign in with GCD instead")
    with page.expect_response("**/gcd_api_v2/production/sign-in") as response:
        card.get_by_role("button", name="Sign in and enable GCD", exact=True).click()
    assert response.value.ok
    saved = response.value.json()
    assert saved["enabled"] and saved["credential_configured"] and saved["last_status"] == "ok"
    expect(card.get_by_role("status")).to_contain_text("verified token is saved")
    expect(card.get_by_label("Enable GCD API", exact=True)).to_be_checked()
    expect(card.get_by_label("GCD username", exact=True)).to_have_value("")
    expect(card.get_by_label("GCD password", exact=True)).to_have_value("")
    expect(order.locator("[data-source-label]")).to_have_text(draft)
    assert TOKEN not in page.content()
    with page.expect_response("**/api/v1/metadata/priorities") as priority:
        page.get_by_role("button", name="Save metadata priority", exact=True).click()
    assert priority.value.ok
    result = next(row for row in priority.value.json() if row["source"] == "gcd_api_v2")
    assert result["enabled"] and result["credential_configured"]
    assert result["revision"] == saved["revision"] + 1


@pytest.mark.parametrize("status", [400, 429, 502, 504, 409, 500])
def test_gcd_sign_in_failure_is_safe_and_clears_fields(gcd_page, status):
    page = gcd_page
    card = page.get_by_test_id("gcd-api-access")
    fill_sign_in(card)
    page.route(
        "**/gcd_api_v2/production/sign-in",
        lambda route: route.fulfill(
            status=status,
            headers={"Retry-After": "synthetic-browser-password"} if status == 429 else {},
            json={"detail": "synthetic-browser-password"},
        ),
    )
    card.get_by_role("button", name="Sign in and enable GCD", exact=True).click()
    expect(card.get_by_role("alert")).to_be_visible()
    expect(card.get_by_label("GCD username", exact=True)).to_have_value("")
    expect(card.get_by_label("GCD password", exact=True)).to_have_value("")
    assert "synthetic-browser-password" not in card.inner_text()
    assert TOKEN not in page.content()
    if status == 429:
        expect(card.get_by_role("alert")).to_contain_text("Wait before signing in again")
    if status in {409, 500}:
        card.get_by_role("button", name="Load saved GCD API settings", exact=True).click()
        expect(card.get_by_role("alert")).not_to_be_visible()


@pytest.mark.parametrize(("upstream", "local_status"), [(429, 429), (503, 502)])
def test_gcd_sign_in_shows_server_retry_delay(
    gcd_page, gcd_wire_responses, sign_in_wire, upstream, local_status
):
    card = gcd_page.get_by_test_id("gcd-api-access")
    gcd_wire_responses["POST"] = httpx.Response(
        upstream, headers={"Retry-After": "75"}, json={"detail": "synthetic-browser-password"}
    )
    fill_sign_in(card)
    with gcd_page.expect_response("**/gcd_api_v2/production/sign-in") as result:
        card.get_by_role("button", name="Sign in and enable GCD").click()
    assert result.value.status == local_status and result.value.headers["retry-after"] == "75"
    expect(card.get_by_role("alert")).to_contain_text("75 seconds", timeout=2500)
    expect(card.get_by_role("alert")).to_contain_text("saved source is unchanged")
    expect(card.get_by_label("GCD username", exact=True)).to_have_value("")
    expect(card.get_by_label("GCD password", exact=True)).to_have_value("")
    expect(card.get_by_label("Enable GCD API", exact=True)).not_to_be_checked()
    assert sign_in_wire == ["POST"]
    assert "synthetic-browser-password" not in card.inner_text()


@pytest.mark.parametrize("delay", [5, 75])
def test_gcd_connection_check_announces_current_result_and_respects_hold(
    gcd_page, gcd_wire_responses, sign_in_wire, delay
):
    page = gcd_page
    card = page.get_by_test_id("gcd-api-access")
    card.get_by_label("Enable GCD API", exact=True).check()
    card.get_by_label("GCD API token", exact=True).fill(f"{TOKEN}-held-{delay}")
    save(page)
    health = page.get_by_test_id("metadata-source-health")
    check = health.get_by_role("button", name="Test GCD API", exact=True)
    row = health.get_by_text("GCD API", exact=True).locator("..")
    gcd_wire_responses["GET"] = httpx.Response(401)
    check.click()
    expect(row.get_by_text("Authentication required", exact=True)).to_be_visible()
    # Reload to start the next check with the persisted authentication hold.
    page.reload()
    expect(row.get_by_text("Authentication required", exact=True)).to_be_visible()
    gcd_wire_responses["GET"] = httpx.Response(429, headers={"Retry-After": str(delay)})
    with page.expect_response("**/sources/gcd_api_v2/test") as result:
        check.click()
    assert result.value.json()["outcome"]["status"] == "rate_limited"
    expect(health.get_by_role("status")).to_have_text(
        f"GCD API: Rate limited. Wait at least {delay} seconds before retrying.", timeout=2500
    )
    expect(row.get_by_text("Rate limited", exact=True)).to_be_visible()
    expect(row.get_by_text("Requests can resume after", exact=False)).to_be_visible()
    with page.expect_response("**/sources/gcd_api_v2/test") as held:
        check.click()
    outcome = held.value.json()["outcome"]
    assert outcome["status"] == "rate_limited"
    if delay == 5:
        assert 5 < outcome["retry_after_seconds"] <= 60
    assert sign_in_wire == ["GET", "GET"]


def test_gcd_sign_in_disclosure_clears_drafts_and_cannot_overwrite_api_drafts(gcd_page):
    card = gcd_page.get_by_test_id("gcd-api-access")
    fill_sign_in(card)
    card.get_by_text("Sign in with GCD instead", exact=True).click()
    card.get_by_text("Sign in with GCD instead", exact=True).click()
    expect(card.get_by_label("GCD username", exact=True)).to_have_value("")
    expect(card.get_by_label("GCD password", exact=True)).to_have_value("")
    card.get_by_label("GCD API token", exact=True).fill(TOKEN)
    expect(card.get_by_label("GCD username", exact=True)).to_be_disabled()
    expect(card.get_by_role("button", name="Sign in and enable GCD", exact=True)).to_be_disabled()
    expect(
        card.get_by_text("Save or undo your pending GCD settings changes before signing in.")
    ).to_be_visible()


def test_sign_in_cannot_supersede_pending_disable_or_token_removal(gcd_page):
    page = gcd_page
    card = page.get_by_test_id("gcd-api-access")
    enabled = card.get_by_label("Enable GCD API", exact=True)
    enabled.check()
    card.get_by_label("GCD API token", exact=True).fill(TOKEN)
    save(page)
    fill_sign_in(card)
    username = card.get_by_label("GCD username", exact=True)
    submit = card.get_by_role("button", name="Sign in and enable GCD", exact=True)
    exchanges = []
    page.on("request", lambda req: exchanges.append(1) if req.url.endswith("/sign-in") else None)
    enabled.uncheck()
    expect(username).to_be_disabled()
    submit.evaluate("button => button.form.requestSubmit()")
    enabled.check()
    expect(submit).to_be_enabled()
    card.get_by_role("button", name="Remove token").click()
    expect(submit).to_be_disabled()
    submit.evaluate("button => button.form.requestSubmit()")
    page.locator("#pb-confirm-dialog").get_by_role("button", name="Cancel").click()
    expect(submit).to_be_enabled()
    assert not exchanges


@pytest.fixture
def gcd_flag(seeded_server, monkeypatch, request):
    if getattr(request, "param", None) == "stable-default":
        monkeypatch.setattr(pullbox, "__version__", "2.0.0")
        monkeypatch.delenv("PULLBOX_METADATA_GCD_API_V2_ENABLED", raising=False)
        monkeypatch.setitem(PullboxSettings.model_config, "env_file", None)
    else:
        monkeypatch.setenv("PULLBOX_METADATA_GCD_API_V2_ENABLED", "true")
    get_settings.cache_clear()
    yield
    monkeypatch.undo()
    get_settings.cache_clear()


@pytest.fixture
def gcd_page(authed_page, seeded_server, gcd_flag):
    page = authed_page
    SettingsPage(page, seeded_server).goto("metadata")
    csrf = page.evaluate("readCsrfTokenFromBody()")
    endpoint = seeded_server + "/api/v1/metadata/sources/gcd_api_v2/production"
    original = next(
        row
        for row in page.request.get(seeded_server + "/api/v1/metadata/sources").json()
        if row["source"] == "gcd_api_v2"
    )
    assert not original["credential_configured"]
    yield page
    page.unroute_all(behavior="ignoreErrors")
    current = next(
        row
        for row in page.request.get(seeded_server + "/api/v1/metadata/sources").json()
        if row["source"] == "gcd_api_v2"
    )
    response = page.request.put(
        endpoint,
        data={
            **{
                key: original[key]
                for key in ("enabled", "priority", "domain_priorities", "settings")
            },
            "revision": current["revision"],
            "clear_credential": True,
        },
        headers={"X-CSRF-Token": csrf, "X-GCD-Credential-Origin": "https://www.comics.org"},
    )
    assert response.ok


def verify_draft(card):
    page = card.page
    value = card.get_by_label("GCD API token", exact=True).input_value()

    def probe(route):
        assert route.request.post_data_json["credential"] == value
        assert route.request.headers["x-gcd-credential-origin"] == "https://www.comics.org"
        route.fulfill(json={"source": "gcd_api_v2", "status": "ok"})

    page.route("**/gcd_api_v2/production/test-token", probe, times=1)
    card.get_by_role("button", name="Test token", exact=True).click()
    expect(card.get_by_role("status")).to_contain_text("Token verified")


def save(page):
    card = page.get_by_test_id("gcd-api-access")
    if card.get_by_label("GCD API token", exact=True).input_value():
        verify_draft(card)
    with page.expect_response("**/api/v1/metadata/sources/gcd_api_v2/production") as response:
        card.get_by_role("button", name="Save token", exact=True).click()
    assert response.value.status == 200
    expect(page.get_by_test_id("gcd-api-access").get_by_role("status")).to_contain_text("saved")
    return response.value


def test_gcd_token_card_does_not_save_an_unverified_edit(gcd_page, sign_in_wire):
    card = gcd_page.get_by_test_id("gcd-api-access")
    token = card.get_by_label("GCD API token", exact=True)
    save_button = card.get_by_role("button", name="Save token", exact=True)
    token.fill(TOKEN)
    expect(save_button).to_be_disabled()
    card.get_by_role("button", name="Test token", exact=True).click()
    expect(save_button).to_be_enabled()
    assert sign_in_wire == ["GET"]
    token.fill(TOKEN + "-changed")
    expect(save_button).to_be_disabled()
    expect(card.get_by_role("button", name="Remove token")).to_be_hidden()


def test_gcd_token_save_preserve_disable_and_explicit_clear(gcd_page):
    page = gcd_page
    requests = []
    page.on("request", lambda request: requests.append(request.url))
    card = page.get_by_test_id("gcd-api-access")
    expect(card).to_be_visible()
    token = card.get_by_label("GCD API token", exact=True)
    assert token.get_attribute("type") == "password"
    card.get_by_label("Enable GCD API", exact=True).check()
    token.fill(TOKEN)
    response = save(page)
    assert response.json()["credential_configured"] is True
    assert TOKEN not in response.text()
    expect(token).to_have_value("")
    page.reload()
    expect(card.get_by_label("Enable GCD API", exact=True)).to_be_checked()
    expect(
        card.locator("#gcd-api-token-status").get_by_text("Current stored token:")
    ).to_be_visible()
    assert TOKEN not in page.content()
    card.get_by_label("Enable GCD API", exact=True).uncheck()
    assert save(page).json()["credential_configured"] is True
    expect(card.locator("#gcd-api-token-status")).to_contain_text("•••••" + TOKEN[-5:])
    card.get_by_role("button", name="Remove token", exact=True).click()
    with page.expect_response("**/gcd_api_v2/production") as removed:
        page.locator("#pb-confirm-dialog").get_by_role("button", name="Remove token").click()
    assert not removed.value.json()["credential_configured"]
    assert not any(url.endswith("/test") or "comics.org" in url for url in requests)


@pytest.mark.parametrize(
    ("gcd_flag", "refresh_result"),
    [
        ("edge-opt-in", "fresh"),
        ("edge-opt-in", "failed"),
        ("edge-opt-in", "stale"),
        ("stable-default", "fresh"),
    ],
    indirect=["gcd_flag"],
)
def test_gcd_manual_token_save_to_first_connection_check(
    sign_in_wire, gcd_page, seeded_server, refresh_result
):
    page = gcd_page
    settings = SettingsPage(page, seeded_server)
    settings.goto("general")
    settings.switch_tab("metadata")
    health = page.get_by_test_id("metadata-source-health")
    check = health.get_by_role("button", name="Test GCD API", exact=True)
    expect(check).to_be_disabled()
    card = page.get_by_test_id("gcd-api-access")
    expect(card).to_be_visible()
    expect(card.get_by_label("Enable GCD API", exact=True)).not_to_be_checked()
    card.get_by_label("Enable GCD API", exact=True).check()
    card.get_by_label("GCD API token", exact=True).fill(TOKEN)
    probes = []
    page.on("request", lambda req: probes.append(req.url) if req.url.endswith("/test") else None)
    expect(card.get_by_role("status")).to_contain_text("Unsaved changes")
    if refresh_result == "failed":
        page.route("**/api/v1/metadata/sources", lambda route: route.fulfill(status=503), times=1)
    elif refresh_result == "stale":
        before = page.request.get(f"{seeded_server}/api/v1/metadata/sources").json()
        page.route("**/api/v1/metadata/sources", lambda route: route.fulfill(json=before), times=1)
    assert save(page).json()["enabled"]
    expect(
        card.locator("#gcd-api-token-status").get_by_text("Current stored token:")
    ).to_be_visible()
    expect(check).to_be_enabled(timeout=2500)
    row = health.get_by_text("GCD API", exact=True).locator("..")
    expect(row.get_by_text("Not checked yet", exact=True)).to_be_visible()
    assert not probes
    assert not sign_in_wire
    with page.expect_response("**/sources/gcd_api_v2/test") as response:
        check.click()
    assert response.value.ok
    assert response.value.json()["outcome"]["status"] == "ok"
    expect(health.get_by_role("status")).to_contain_text("GCD API: Ready.")
    page.reload()
    expect(check).to_be_enabled()
    expect(card.get_by_label("Enable GCD API", exact=True)).to_be_checked()
    card.get_by_label("Enable GCD API", exact=True).uncheck()
    page.route("**/api/v1/metadata/sources", lambda route: route.fulfill(status=503), times=1)
    assert save(page).json()["availability"] == "disabled"
    expect(row.get_by_text("Disabled", exact=True)).to_be_visible()
    expect(check).to_be_disabled()
    expect(
        card.locator("#gcd-api-token-status").get_by_text("Current stored token:")
    ).to_be_visible()
    assert len(probes) == 1
    assert sign_in_wire == ["GET"]
    assert TOKEN not in page.content()


@pytest.mark.parametrize("action", ["enable", "disable", "sign-in"])
def test_gcd_lost_response_reloads_saved_access_without_replaying_it(
    gcd_page, sign_in_wire, action
):
    page = gcd_page
    card = page.get_by_test_id("gcd-api-access")
    enabled = card.get_by_label("Enable GCD API", exact=True)
    token = card.get_by_label("GCD API token", exact=True)
    submit = card.get_by_role("button", name="Save token", exact=True)
    health = page.get_by_test_id("metadata-source-health")
    check = health.get_by_role("button", name="Test GCD API", exact=True)
    row = health.get_by_text("GCD API", exact=True).locator("..")
    order = page.get_by_test_id("metadata-order-global")
    if action == "disable":
        enabled.check()
        token.fill(TOKEN)
        save(page)
        expect(check).to_be_enabled()
    else:
        expect(check).to_be_disabled()
    original_order = order.locator("[data-source-label]").all_text_contents()
    order.locator('[data-order-direction="down"]').first.click()
    draft = order.locator("[data-source-label]").all_text_contents()
    writes, probes = [], []

    def lose_reply(route):
        response = route.fetch()
        assert response.ok
        writes.append(route.request.method)
        route.abort()

    endpoint = "**/gcd_api_v2/production"
    page.route(endpoint + ("/sign-in" if action == "sign-in" else ""), lose_reply)
    page.on("request", lambda req: probes.append(req.url) if req.url.endswith("/test") else None)
    if action == "sign-in":
        fill_sign_in(card)
        card.get_by_role("button", name="Sign in and enable GCD").click()
    else:
        enabled.set_checked(action == "enable")
        if action == "enable":
            token.fill(TOKEN)
            verify_draft(card)
        submit.click()
    expect(card.get_by_role("alert")).to_contain_text("Load saved")
    if action == "sign-in":
        expect(card.get_by_label("GCD username", exact=True)).to_be_disabled()
    card.get_by_role("button", name="Load saved GCD API settings").click()
    if action == "sign-in":
        expect(card.get_by_label("GCD username", exact=True)).to_be_enabled()
    expect(
        card.locator("#gcd-api-token-status").get_by_text("Current stored token:")
    ).to_be_visible()
    expect(card.get_by_role("alert")).to_be_hidden()
    expect(token).to_have_value("")
    expect(
        row.get_by_text(
            {"enable": "Not checked yet", "disable": "Disabled", "sign-in": "Ready"}[action],
            exact=True,
        )
    ).to_be_visible(timeout=2500)
    expect(check).to_be_enabled(enabled=action != "disable")
    expect(order.locator("[data-source-label]")).to_have_text(draft)
    assert writes == ["POST" if action == "sign-in" else "PUT"] and not probes
    page.get_by_test_id("metadata-source-priority").get_by_role(
        "button", name="Reset", exact=True
    ).click()
    expect(order.locator("[data-source-label]")).to_have_text(original_order)
    expect(check).to_be_enabled(enabled=action != "disable", timeout=2500)
    if action == "enable":
        check.click()
        expect(health.get_by_role("status")).to_contain_text("GCD API: Ready.")
        assert len(probes) == 1
    assert TOKEN not in page.content()


def test_gcd_priority_and_token_drafts_do_not_overwrite_each_other(gcd_page):
    page = gcd_page
    card = page.get_by_test_id("gcd-api-access")
    order = page.get_by_test_id("metadata-order-global")
    order.locator('[data-order-direction="down"]').first.click()
    draft = order.locator("[data-source-label]").all_text_contents()
    card.get_by_label("Enable GCD API", exact=True).check()
    card.get_by_label("GCD API token", exact=True).fill(TOKEN)
    save(page)
    expect(order.locator("[data-source-label]")).to_have_text(draft)
    card.get_by_label("GCD API token", exact=True).fill(TOKEN + "-next")
    with page.expect_response("**/api/v1/metadata/priorities") as updated:
        page.get_by_role("button", name="Save metadata priority", exact=True).click()
    assert updated.value.status == 200
    expect(card.get_by_label("GCD API token", exact=True)).to_have_value(TOKEN + "-next")
    result = save(page).json()
    expected = next(row for row in updated.value.json() if row["source"] == "gcd_api_v2")
    assert result["priority"] == expected["priority"]
    assert result["revision"] == expected["revision"] + 1


def test_gcd_errors_do_not_echo_token_or_replace_pending_buttons(gcd_page):
    page = gcd_page
    card = page.get_by_test_id("gcd-api-access")
    token = card.get_by_label("GCD API token", exact=True)
    token.fill(TOKEN)
    page.route(
        "**/api/v1/metadata/sources/gcd_api_v2/production",
        lambda route: route.fulfill(status=500, json={"detail": TOKEN}),
    )
    verify_draft(card)
    button = card.get_by_role("button", name="Save token", exact=True)
    button.click()
    expect(card.get_by_role("alert")).to_contain_text("Could not save")
    expect(
        card.get_by_role("button", name="Load saved GCD API settings", exact=True)
    ).to_be_visible()
    assert TOKEN not in card.inner_text()
    expect(token).to_have_value(TOKEN)
    page.unroute_all(behavior="ignoreErrors")
    expect(button).to_be_disabled()
    card.get_by_role("button", name="Load saved GCD API settings").click()
    token.fill(TOKEN)
    verify_draft(card)
    page.evaluate("""() => {
      const fetch = window.fetch.bind(window);
      window.fetch = (url, options) => url.endsWith('/api/v1/metadata/sources/gcd_api_v2/production')
        ? new Promise(() => {}) : fetch(url, options);
    }""")
    button.evaluate("node => { node.retained = true; }")
    button.click()
    expect(button).to_be_disabled()
    assert button.evaluate("node => node.retained")
    expect(card.get_by_label("Enable GCD API", exact=True)).to_be_disabled()


def test_gcd_requires_token_and_disable_before_removing_saved_token(gcd_page):
    page = gcd_page
    card = page.get_by_test_id("gcd-api-access")
    writes = []
    page.on(
        "request", lambda request: writes.append(request.url) if request.method == "PUT" else None
    )
    card.get_by_label("Enable GCD API", exact=True).check()
    card.get_by_role("button", name="Save token", exact=True).click()
    expect(card.get_by_role("alert")).to_contain_text("Enter a token before enabling")
    assert not writes
    card.get_by_label("GCD API token", exact=True).fill("bad token")
    card.get_by_role("button", name="Test token", exact=True).click()
    expect(card.get_by_role("alert")).to_contain_text("without spaces")
    assert not writes
    card.get_by_label("GCD API token", exact=True).fill(TOKEN)
    save(page)
    writes.clear()
    card.get_by_role("button", name="Remove token", exact=True).click()
    page.locator("#pb-confirm-dialog").get_by_role("button", name="Cancel").click()
    expect(card.get_by_role("switch", name="Enable GCD API")).to_be_checked()
    assert not writes


def test_gcd_stale_save_requires_explicit_reload(gcd_page, seeded_server):
    page = gcd_page
    card = page.get_by_test_id("gcd-api-access")
    policies = page.request.get(seeded_server + "/api/v1/metadata/sources").json()
    csrf = page.evaluate("readCsrfTokenFromBody()")
    response = page.request.put(
        seeded_server + "/api/v1/metadata/priorities",
        data={
            "order": [row["source"] for row in policies],
            "revisions": {row["source"]: row["revision"] for row in policies},
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert response.ok
    card.get_by_label("Enable GCD API", exact=True).check()
    card.get_by_label("GCD API token", exact=True).fill(TOKEN)
    verify_draft(card)
    with page.expect_response("**/api/v1/metadata/sources/gcd_api_v2/production") as saved:
        card.get_by_role("button", name="Save token", exact=True).click()
    assert saved.value.status == 409
    expect(card.get_by_role("alert")).to_contain_text("changed in another session")
    expect(card.get_by_label("GCD API token", exact=True)).to_have_value(TOKEN)
    card.get_by_role("button", name="Load saved GCD API settings", exact=True).click()
    expect(card.get_by_label("GCD API token", exact=True)).to_have_value("")
    card.get_by_label("GCD API token", exact=True).fill(TOKEN)
    assert save(page).json()["credential_configured"]


@pytest.mark.parametrize(
    "theme,width,os_scheme",
    [
        ("light", 1280, "dark"),
        ("dark", 390, "light"),
        ("system", 1280, "light"),
        ("system", 390, "dark"),
    ],
)
def test_gcd_access_uses_standard_buttons_and_accessible_layout(gcd_page, theme, width, os_scheme):
    assert theme in {"light", "dark", "system"}, "Test an actual Pullbox theme choice"
    page = gcd_page
    page.set_viewport_size({"width": width, "height": 900})
    page.emulate_media(color_scheme=os_scheme)
    page.evaluate("theme => applyTheme(theme)", theme)
    resolved = os_scheme if theme == "system" else theme
    expect(page.locator("html")).to_have_attribute("data-theme", resolved)
    assert page.evaluate("localStorage.getItem('pullbox-theme')") == (
        None if theme == "system" else theme
    )
    page.reload()
    expect(page.locator("html")).to_have_attribute("data-theme", resolved)
    if theme == "system":
        resolved = "dark" if os_scheme == "light" else "light"
        page.emulate_media(color_scheme=resolved)
        expect(page.locator("html")).to_have_attribute("data-theme", resolved)
    card = page.get_by_test_id("gcd-api-access")
    expect(card).to_be_visible()
    expect(card.get_by_role("link", name="Grand Comics Database", exact=True)).to_have_attribute(
        "href", "https://www.comics.org/"
    )
    expect(card.get_by_role("link", name="CC BY-SA 4.0", exact=True)).to_have_attribute(
        "href", "https://creativecommons.org/licenses/by-sa/4.0/"
    )
    expect(card).to_contain_text("Cover images belong to their respective copyright holders.")
    toggle = card.get_by_role("button", name="Sign in with GCD instead")
    panel = card.locator("#gcd-sign-in-panel")
    expect(panel).to_be_hidden()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    if width >= 640:
        left = toggle.bounding_box()
        right = card.get_by_role("button", name="Test token").bounding_box()
        assert left["x"] + left["width"] < right["x"] and abs(left["y"] - right["y"]) < 2
    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(panel).to_be_visible()
    assert panel.bounding_box()["y"] >= toggle.bounding_box()["y"] + toggle.bounding_box()["height"]
    assert "btn-primary" in card.get_by_role(
        "button", name="Sign in and enable GCD", exact=True
    ).get_attribute("class")
    assert "btn-primary" in card.get_by_role("button", name="Save token", exact=True).get_attribute(
        "class"
    )
    assert_no_axe_violations(
        page, name=f"gcd-api-{theme}-{os_scheme}", include=['[data-testid="gcd-api-access"]']
    )
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_gcd_access_is_hidden_when_flag_is_disabled(authed_page, seeded_server, monkeypatch):
    monkeypatch.setenv("PULLBOX_METADATA_GCD_API_V2_ENABLED", "false")
    get_settings.cache_clear()
    try:
        SettingsPage(authed_page, seeded_server).goto("metadata")
        expect(authed_page.get_by_test_id("gcd-api-access")).to_have_count(0)
        health = authed_page.get_by_test_id("metadata-source-health")
        expect(health.get_by_text("Disabled by a deployment setting", exact=True)).to_be_visible()
        expect(
            health.get_by_text("PULLBOX_METADATA_GCD_API_V2_ENABLED=true", exact=False)
        ).to_be_visible()
        expect(health.get_by_role("button", name="Test GCD API")).to_be_disabled()
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


@pytest.mark.parametrize("gcd_flag", ["stable-default"], indirect=True)
def test_stable_opt_out_gates_a_saved_connection_without_erasing_it(
    sign_in_wire, gcd_page, seeded_server, monkeypatch
):
    page = gcd_page
    card = page.get_by_test_id("gcd-api-access")
    enable = card.get_by_label("Enable GCD API", exact=True)
    enable.check()
    card.get_by_label("GCD API token", exact=True).fill(TOKEN)
    saved = save(page).json()
    assert saved["enabled"] and saved["credential_configured"]
    endpoint = seeded_server + "/api/v1/metadata/sources"
    with monkeypatch.context() as override:
        override.setenv("PULLBOX_METADATA_GCD_API_V2_ENABLED", "false")
        get_settings.cache_clear()
        page.reload()
        expect(card).to_have_count(0)
        policy = next(
            row for row in page.request.get(endpoint).json() if row["source"] == "gcd_api_v2"
        )
        assert policy["availability"] == "feature_disabled"
        assert policy["enabled"] and policy["credential_configured"]
        checked = page.request.post(
            endpoint + "/gcd_api_v2/test",
            headers={"X-CSRF-Token": page.evaluate("readCsrfTokenFromBody()")},
        )
        assert checked.ok and checked.json()["outcome"]["status"] == "feature_disabled"
    get_settings.cache_clear()
    page.reload()
    expect(enable).to_be_checked()
    expect(
        card.locator("#gcd-api-token-status").get_by_text("Current stored token:")
    ).to_be_visible()
    expect(page.get_by_role("button", name="Test GCD API", exact=True)).to_be_enabled()
    assert not sign_in_wire


def test_open_gcd_result_explains_deployment_opt_out_on_preview(
    gcd_page, seeded_server, sign_in_wire, monkeypatch
):
    page = gcd_page
    card = page.get_by_test_id("gcd-api-access")
    card.get_by_label("Enable GCD API", exact=True).check()
    card.get_by_label("GCD API token", exact=True).fill(TOKEN)
    assert save(page).ok
    page.goto(seeded_server + "/series/add?q=Badrock&source=gcd_api_v2")
    result = page.get_by_test_id("add-series-results-list").get_by_role(
        "button", name="Add", exact=True
    )
    expect(result).to_have_attribute("data-series-source", "gcd_api_v2")
    assert sign_in_wire
    before = list(sign_in_wire)
    with monkeypatch.context() as override:
        override.setenv("PULLBOX_METADATA_GCD_API_V2_ENABLED", "false")
        get_settings.cache_clear()
        with page.expect_response("**/api/v1/metadata/series/preview"):
            result.click()
        dialog = page.get_by_test_id("add-series-dialog")
        expect(dialog).to_contain_text("disabled by a deployment setting")
        expect(dialog.get_by_role("button", name="Add series", exact=True)).to_be_disabled()
        assert sign_in_wire == before
    get_settings.cache_clear()
