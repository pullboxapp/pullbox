"""Exercise metadata cache cleanup without making any provider requests."""

from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import expect
from sqlalchemy import update

from pullbox.core.metadata_identity import MetadataSource
from pullbox.database import get_session_factory
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.schemas.metadata_sources import SourceCapability
from pullbox.services.metadata_read_cache import _address
from tests.e2e.accessibility import assert_no_axe_violations

pytestmark = pytest.mark.e2e


def test_cache_settings_and_utility(authed_page, seeded_server):
    async def seed():
        now = datetime.now(UTC)
        async with get_session_factory().begin() as db:
            source = MetadataSource.METRON_API
            await db.execute(
                update(MetadataSourceConfig)
                .where(MetadataSourceConfig.source == source.value)
                .values(revision=2)
            )
            for revision, number, ttl in ((1, "12", 1), (2, "12", 1), (1, "13", -1)):
                key, request = _address(source, revision, SourceCapability.ISSUE_DETAILS, number, 1)
                db.add(
                    Entry(
                        provider_name=source.value,
                        cache_key=key,
                        cache_kind="source-read-v1",
                        request=request,
                        payload={},
                        fetched_at=now - timedelta(hours=2),
                        expires_at=now + timedelta(hours=ttl),
                    )
                )

    seeded_server.run_on_server(seed())
    page = authed_page
    page.goto(f"{seeded_server}/settings?tab=metadata")
    card = page.get_by_test_id("metadata-cache")
    card.get_by_role("link", name="Manage metadata cache").click()
    obsolete = card.get_by_role("button", name="Clear obsolete")
    confirm = card.get_by_role("button", name="Confirm clear")
    expired = card.get_by_role("button", name="Clear expired")
    expect(expired).to_be_enabled()
    expect(card.get_by_role("region", name="Stored responses")).to_contain_text("Retained evidence")
    obsolete.click()
    expect(card.get_by_text("Clear obsolete responses across all providers?")).to_be_visible()
    card.get_by_role("button", name="Cancel").click()
    expect(obsolete).to_be_focused()
    obsolete.click()
    confirm.click()
    expect(page.get_by_text("Obsolete metadata responses cleared.")).to_be_visible()
    expect(obsolete).to_be_disabled()
    expired.click()
    expect(page.get_by_text("Expired metadata responses cleared.")).to_be_visible()
    expect(expired).to_be_disabled()
    clear = card.get_by_role("button", name="Clear cache for Metron")
    clear.click()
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
