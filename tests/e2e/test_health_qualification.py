"""Click through the actual scoped Health endpoint, substituting only the remote service."""

import pytest
from playwright.sync_api import expect

from pullbox.core.encryption import encrypt_secret
from pullbox.database import get_session_factory
from pullbox.models.indexer import IndexerConfig, IndexerType
from pullbox.providers.base import ProviderHealthResult
from pullbox.providers.indexer.newznab import NewznabIndexer

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("failure", ["unreachable", "timeout"])
def test_mobile_service_failure_then_recovery(
    authed_page, seeded_server, monkeypatch, browser_name, failure
):
    async def seed():
        async with get_session_factory().begin() as db:
            entries = [
                IndexerConfig(
                    name=f"Offline {browser_name} {failure} {i}",
                    url=f"https://service-{browser_name}-{failure}-{i}.invalid",
                    indexer_type=IndexerType.NEWZNAB,
                    enabled=True,
                    api_key=encrypt_secret("offline-test"),
                )
                for i in (1, 2)
            ]
            db.add_all(entries)
            await db.flush()
            return [entry.id for entry in entries]

    key, peer = seeded_server.run_on_server(seed())
    calls = []

    async def check(self):
        calls.append(self.name)
        if len(calls) == 1:
            if failure == "timeout":
                raise TimeoutError("private fixture detail")
            return ProviderHealthResult(False, "Unavailable", 25)
        return ProviderHealthResult(True, "OK", 50, {"categories": "2"})

    monkeypatch.setattr(NewznabIndexer, "test_connection", check)
    page = authed_page
    page.set_viewport_size({"width": 375, "height": 812})
    page.goto(f"{seeded_server}/settings?tab=indexers")
    badge = page.get_by_test_id(f"settings-indexers-health-{key}")
    expect(badge).to_have_text("Not checked")
    badge.click()
    expect(page).to_have_url(f"{seeded_server}/health/indexers/{key}")
    grade = page.locator(".health-detail-card__title-row .pill")
    expect(grade).to_have_text("Not checked")
    assert not calls
    for label in ("Unhealthy", "Healthy"):
        with page.expect_response(f"**/api/v1/health/indexers/{key}/refresh") as response:
            page.get_by_test_id("health-detail-refresh-button").click()
        assert response.value.ok
        expect(grade).to_have_text(label)
        history = page.get_by_test_id("health-history-results")
        expect(page.locator("body")).not_to_contain_text("private fixture detail")
        if label == "Unhealthy":
            message = "Check timed out" if failure == "timeout" else "Indexer unreachable"
            expect(page.locator(".health-detail-card__stats")).to_contain_text(message)
            expect(page.get_by_test_id("health-subject-settings")).to_be_visible()
        else:
            expect(history).to_contain_text("Healthy")
            expect(page.locator(".health-detail-card__stats")).to_contain_text("Indexer reachable")
        expect(history).to_contain_text("Unhealthy")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.get_by_test_id("health-subject-settings").click()
        expect(badge).to_have_text(label)
        expect(page.get_by_test_id(f"settings-indexers-health-{peer}")).to_have_text("Not checked")
        if label == "Unhealthy":
            badge.click()
    assert calls == [f"Offline {browser_name} {failure} 1"] * 2
