"""Confirming a cached release never needs a live catalog or detail lookup."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from playwright.sync_api import expect

from pullbox.api.v1 import locg_links
from pullbox.database import get_session_factory
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.whats_new import WhatsNewCacheKind, WhatsNewReleaseCache
from pullbox.providers.metadata.locg import LocgDiscovery
from pullbox.services.locg_cache import LocgStore

pytestmark = pytest.mark.e2e


def test_link_cached_release_while_live_access_paused(authed_page, seeded_server, monkeypatch):
    reader = AsyncMock()

    async def prepare():
        store = LocgStore(get_session_factory())
        async with store.factory.begin() as db:
            db.add(
                SeriesExternalIdentity(
                    series_id=1,
                    identity_namespace="locg",
                    external_id="42",
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
            item = dict(
                series=dict(title="Batman", locg_series_id=42),
                locg_series_id=42,
                locg_issue_id=74,
                locg_url="https://leagueofcomicgeeks.com/comic/74/batman-1",
                issue_number="1",
                title="Batman #1",
                store_date="2016-06-15",
                price="3.99",
                currency="USD",
            )
            now = datetime.now(UTC)
            db.add(
                WhatsNewReleaseCache(
                    cache_kind=WhatsNewCacheKind.CURRENT_WEEK,
                    cache_key="week:cached",
                    payload={"issues": [item]},
                    fetched_at=now,
                    last_successful_refresh_at=now,
                )
            )
        started = await store.reserve("Issue details")
        await store.finish(started, 403, hold=True, challenge_confirmed=True)
        return LocgDiscovery(reader, store=store)

    discovery = seeded_server.run_on_server(prepare())
    monkeypatch.setattr(locg_links, "get_discovery", lambda request: discovery)
    page = authed_page
    paths = []
    page.on(
        "request",
        lambda request: (
            paths.append(request.url.rsplit("/", 1)[-1])
            if "/metadata-links/locg/" in request.url
            else None
        ),
    )
    page.goto(f"{seeded_server}/issues/1")
    page.evaluate("window._pb.config.dateFormat = 'YYYY-MM-DD'")
    card = page.get_by_test_id("issue-metadata-links")
    card.get_by_role("button", name="Link provider", exact=True).click()
    dialog = page.get_by_role("dialog", name="Link issue metadata provider")
    trigger = dialog.locator("#issue-link-source-trigger")
    if "LOCG" not in trigger.inner_text():
        trigger.click()
        page.get_by_role("option", name="LOCG (experimental)").click()
    dialog.get_by_role("button", name="Browse provider issues").click()
    for phase in ("results", "review"):
        panel = dialog.get_by_test_id("issue-link-" + phase)
        expect(panel).to_contain_text("Cached from What's New")
        expect(panel).to_contain_text("2016-06-15")
        expect(panel).to_contain_text("3.99 USD")
        if phase == "results":
            dialog.get_by_role("button", name="Review issue 1", exact=True).click()
    dialog.get_by_role("button", name="Link this issue").click()
    expect(dialog).not_to_be_visible()
    expect(card).to_contain_text("LOCG issue linked")
    page.reload()
    expect(card).to_contain_text("LOCG 74")
    assert paths == ["candidates", "preview", "confirm"]
    assert not reader.mock_calls
