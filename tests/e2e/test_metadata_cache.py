"""Exercise metadata cache cleanup without making any provider requests."""

from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import expect

from pullbox.database import get_session_factory
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from tests.e2e.accessibility import assert_no_axe_violations

pytestmark = pytest.mark.e2e


def test_cache_settings_and_utility(authed_page, seeded_server):
    async def seed():
        now = datetime.now(UTC)
        async with get_session_factory().begin() as db:
            db.add(
                Entry(
                    provider_name="metron_api",
                    cache_key="fixture",
                    cache_kind="source-read-v1",
                    request={},
                    payload={},
                    fetched_at=now,
                    expires_at=now + timedelta(hours=1),
                )
            )

    seeded_server.run_on_server(seed())
    page = authed_page
    page.goto(f"{seeded_server}/settings?tab=metadata")
    card = page.get_by_test_id("metadata-cache")
    card.get_by_role("link", name="Manage metadata cache").click()
    clear = card.get_by_role("button", name="Clear cache for Metron")
    clear.click()
    confirm = card.get_by_role("button", name="Confirm clear")
    expect(confirm).to_be_visible()
    assert_no_axe_violations(
        page, name="metadata-cache", include=['[data-testid="metadata-cache"]']
    )
    card.get_by_role("button", name="Cancel").click()
    expect(confirm).to_be_hidden()
    clear.click()
    confirm.click()
    expect(page.get_by_text("Metron metadata cache cleared.")).to_be_visible()
    expect(clear).to_be_disabled()
    page.set_viewport_size({"width": 390, "height": 800})
    expect(card).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
