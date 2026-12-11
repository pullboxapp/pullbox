"""General settings control the API and artwork route without exposing saved secrets."""

import pytest
from playwright.sync_api import expect

from tests.e2e.pages.settings import SettingsPage

pytestmark = pytest.mark.e2e


def test_metadata_proxy_settings(authed_page, seeded_server):
    page = authed_page
    SettingsPage(page, seeded_server).goto("general")
    card = page.get_by_test_id("metadata-proxy")
    toggle = card.get_by_role("switch", name="Enable proxy")
    expect(toggle).not_to_be_checked()
    toggle.click()
    card.get_by_label("Proxy host").fill("proxy.test")
    card.get_by_label("Proxy port").fill("3128")
    card.get_by_test_id("metadata-proxy-scheme").click()
    page.get_by_role("option", name="SOCKS5").click()
    card.get_by_label("Proxy username").fill("synthetic-user")
    card.get_by_label("Proxy password").fill("synthetic-password")
    card.get_by_role("switch", name="Metron").click()
    page.route(
        "**/config/metadata-proxy/test",
        lambda route: route.fulfill(json={"message": "Proxy connection succeeded."}),
    )
    card.get_by_role("button", name="Test connection").click()
    expect(card.get_by_role("status")).to_contain_text("succeeded")
    try:
        card.get_by_role("button", name="Save proxy").click()
        expect(card.get_by_role("status")).to_contain_text("saved")
        page.reload()
        expect(toggle).to_be_checked()
        expect(card.get_by_role("switch", name="Metron")).to_be_checked()
        expect(card.get_by_role("switch", name="GCD API")).not_to_be_checked()
        expect(card.get_by_role("switch", name="Comic Vine")).not_to_be_checked()
        expect(card.get_by_test_id("metadata-proxy-scheme")).to_contain_text("SOCKS5")
        expect(card.get_by_label("Proxy password")).to_have_value("")
        assert "synthetic-password" not in page.content()
        toggle.click()
        card.get_by_role("button", name="Save proxy").click()
        expect(card.get_by_role("status")).to_contain_text("saved")
        page.reload()
        expect(toggle).not_to_be_checked()
    finally:
        page.unroute_all(behavior="ignoreErrors")
        response = page.request.put(
            seeded_server + "/api/v1/config/metadata-proxy",
            data={"clear_credentials": True},
            headers={"X-CSRF-Token": page.evaluate("readCsrfTokenFromBody()")},
        )
        assert response.ok
