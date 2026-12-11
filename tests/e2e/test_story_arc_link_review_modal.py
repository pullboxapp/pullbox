"""Review a long provider catalog on the arc without navigating or reordering it."""

import asyncio
from threading import Event
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from pullbox.core.metadata_identity import (
    ExactIdentityEvidence,
    ExternalIdentityRef,
    IdentityEvidenceKind,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.core.metadata_identity_events import IdentityEventEvidence, IdentityEventRequest
from pullbox.core.metadata_identity_state import IdentityVerificationAction
from pullbox.database import get_session_factory
from pullbox.models import StoryArc
from pullbox.models.config import SystemConfig
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.services.metadata_arc_catalog import fetch_source_arc_catalog
from pullbox.services.metadata_identity_review import record_identity_observation
from pullbox.services.story_arc_catalog_types import catalog_snapshot
from tests.unit.test_source_arc_catalog_fetch import CatalogAdapter, fetch, registry

pytestmark = pytest.mark.e2e


@pytest.fixture
def review_arc(seeded_server, monkeypatch):
    cv = MetadataSource.COMICVINE_API
    key = str(uuid4().int % 1_000_000_000 + 1)
    adapter = CatalogAdapter(120, cv)
    release = Event()
    adapter.arc.external_id = key

    async def seed():
        native = await fetch(CatalogAdapter(2))
        async with get_session_factory().begin() as session:
            config = await session.scalar(
                select(MetadataSourceConfig).where(MetadataSourceConfig.source == cv.value)
            )
            if config is None:
                session.add(
                    MetadataSourceConfig(source=cv.value, enabled=True, priority=10, revision=1)
                )
            if not await session.get(SystemConfig, "comicvine_api_key"):
                session.add(SystemConfig(key="comicvine_api_key", value="synthetic"))
            arc = StoryArc(
                name="Long provider review",
                diagnostics={"provider_catalog": {"snapshot": catalog_snapshot(native)}},
            )
            session.add(arc)
            await session.flush()
            evidence = IdentityEventEvidence(
                ExactIdentityEvidence(
                    ExternalIdentityRef(
                        IdentityNamespace.COMICVINE, MetadataEntityKind.STORY_ARC, key
                    ),
                    IdentityEvidenceKind.PROVIDER_CROSSWALK,
                    MetadataSource.METRON_API,
                ),
                native.fingerprint,
                source_identity=ExternalIdentityRef(
                    IdentityNamespace.METRON, MetadataEntityKind.STORY_ARC, "42"
                ),
            )
            await record_identity_observation(
                session,
                IdentityEventRequest(uuid4(), arc.id, IdentityVerificationAction.OBSERVE, evidence),
            )
            return arc.id

    async def read(session, option, **kwargs):
        assert option.source is cv and option.external_id == key
        await session.rollback()
        assert await asyncio.to_thread(release.wait, 15)
        return await fetch_source_arc_catalog(
            registry(adapter), cv, key, source_revision=option.source_revision
        )

    monkeypatch.setattr("pullbox.services.story_arc_linked_sources.fetch_current_arc_catalog", read)
    return seeded_server.run_on_server(seed()), release


@pytest.mark.parametrize("width,height", [(1200, 900), (360, 640)])
def test_link_review_stays_on_arc_and_only_body_scrolls(
    authed_page, seeded_server, review_arc, width, height
):
    page = authed_page
    page.set_viewport_size({"width": width, "height": height})
    arc_id, release = review_arc
    url = f"{seeded_server}/story-arcs/{arc_id}"
    page.goto(url)
    opener = page.get_by_role("button", name="Review link", exact=True)
    dialog = page.get_by_role("dialog", name="Review provider link")
    opener.click()
    expect(dialog.get_by_role("status")).to_have_text("Loading provider chapters…")
    release.set()
    body = dialog.get_by_role("region", name="Provider chapter preview")
    expect(body.get_by_role("listitem")).to_have_count(120)
    link = dialog.locator("footer").get_by_role("button", name="Link Comic Vine")
    expect(link).to_be_in_viewport()
    rect = dialog.bounding_box()
    assert rect["x"] >= 0 and rect["x"] + rect["width"] <= width + 1
    assert rect["y"] >= 0 and rect["y"] + rect["height"] <= height + 1
    before = link.bounding_box()
    assert body.evaluate("el => {el.scrollTop=el.scrollHeight; return el.scrollTop>0}")
    expect(body.get_by_role("listitem").last).to_be_in_viewport()
    assert link.bounding_box() == before
    assert page.url == url
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(opener).to_be_focused()
    opener.click()
    link.click()
    expect(dialog).to_be_hidden()
    expect(page.get_by_text("Provider linked.", exact=True)).to_be_visible()
    expect(opener).to_have_count(0)
    assert page.url == url

    check = page.get_by_role("button", name="Review chapter changes", exact=True)
    check.click()
    comparison = page.get_by_role("dialog", name="Review chapter changes")
    results = comparison.get_by_role("region", name="Chapter changes")
    expect(results.get_by_role("listitem")).to_have_count(120)
    expect(comparison.get_by_role("button", name="Save reviewed changes")).to_have_count(0)
    close = comparison.locator("footer").get_by_role("button", name="Close", exact=True)
    expect(close).to_be_in_viewport()
    before = close.bounding_box()
    assert results.evaluate("el => {el.scrollTop=el.scrollHeight; return el.scrollTop>0}")
    assert close.bounding_box() == before
    close.click()
    expect(check).to_be_focused()
    assert page.url == url
