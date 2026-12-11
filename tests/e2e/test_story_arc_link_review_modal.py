"""Review a long provider catalog on the arc without navigating or reordering it."""

import asyncio
from threading import Event
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from pullbox.core.encryption import encrypt_secret
from pullbox.core.metadata_identity import (
    ExactIdentityEvidence,
    ExternalIdentityRef,
    IdentityEvidenceKind,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.core.metadata_identity_events import IdentityEventEvidence, IdentityEventRequest
from pullbox.core.metadata_identity_state import (
    IdentityVerificationAction,
    IdentityVerificationState,
)
from pullbox.database import get_session_factory
from pullbox.models import StoryArc, StoryArcExternalIdentity
from pullbox.models.config import SystemConfig
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.services.metadata_arc_catalog import fetch_source_arc_catalog
from pullbox.services.metadata_identity_review import record_identity_observation
from pullbox.services.story_arc_catalog_types import catalog_snapshot
from tests.e2e.pages.provider_link import check_provider_picker
from tests.unit.test_source_arc_catalog_fetch import CatalogAdapter, registry

pytestmark = pytest.mark.e2e


@pytest.fixture
def review_arc(seeded_server, monkeypatch, request):
    cv = MetadataSource.COMICVINE_API
    key = str(uuid4().int % 1_000_000_000 + 1)
    adapter = CatalogAdapter(120, cv)
    release = Event()
    adapter.arc.external_id = key
    native_adapter = CatalogAdapter(2)
    native_adapter.arc.external_id = key

    async def seed():
        metron = MetadataSource.METRON_API
        native = await fetch_source_arc_catalog(
            registry(native_adapter), metron, key, source_revision=1
        )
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
            metron_config = (
                await session.scalars(
                    select(MetadataSourceConfig).where(MetadataSourceConfig.source == metron.value)
                )
            ).one()
            metron_config.enabled = True
            metron_config.credential_secret = encrypt_secret("test-only")
            arc = StoryArc(
                name="Long provider review",
                diagnostics={
                    "provider_catalog": {
                        "snapshot": catalog_snapshot(native),
                        "snapshot_fingerprint": native.fingerprint,
                    }
                },
            )
            session.add(arc)
            await session.flush()
            session.add(
                StoryArcExternalIdentity(
                    story_arc_id=arc.id,
                    source="metron",
                    namespace="story_arc",
                    external_id=key,
                    verification_state=IdentityVerificationState.VERIFIED,
                )
            )
            if not getattr(request, "param", True):
                return arc.id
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
                    IdentityNamespace.METRON, MetadataEntityKind.STORY_ARC, key
                ),
            )
            await record_identity_observation(
                session,
                IdentityEventRequest(uuid4(), arc.id, IdentityVerificationAction.OBSERVE, evidence),
            )
            return arc.id

    async def read(session, option, **kwargs):
        assert option.external_id == key
        await session.rollback()
        if option.source is MetadataSource.METRON_API:
            return await fetch_source_arc_catalog(
                registry(native_adapter), option.source, key, source_revision=option.source_revision
            )
        assert option.source is cv
        assert await asyncio.to_thread(release.wait, 15)
        return await fetch_source_arc_catalog(
            registry(adapter), cv, key, source_revision=option.source_revision
        )

    monkeypatch.setattr("pullbox.services.story_arc_linked_sources.fetch_current_arc_catalog", read)
    monkeypatch.setattr("pullbox.ui.story_arc_source_routes.fetch_current_arc_catalog", read)
    return seeded_server.run_on_server(seed()), release, key


@pytest.mark.parametrize("review_arc", [False], indirect=True)
def test_search_then_review_and_link_without_a_suggestion(
    authed_page, seeded_server, review_arc, monkeypatch
):
    arc_id, release, key = review_arc
    page = authed_page

    async def search(request, session, *, q, page, source, base_url):
        assert source is MetadataSource.COMICVINE_API and q == "Long provider review"
        return {
            "results": [
                {
                    "metadata": {
                        "title": "Matching arc",
                        "provider_id": key,
                        "declared_issue_count": 120,
                    },
                    "existing_id": None,
                    "source_label": "Comic Vine",
                }
            ]
        }

    monkeypatch.setattr("pullbox.ui.story_arc_provider_picker.arc_search_context", search)
    url = f"{seeded_server}/story-arcs/{arc_id}"
    page.goto(url)
    card = page.get_by_role("region", name="Metadata Sources", exact=True)
    card.get_by_role("button", name="Link provider", exact=True).click()
    picker = page.get_by_role("dialog", name="Link metadata provider", exact=True)
    expect(picker.get_by_role("button", name="Review link")).to_have_count(0)
    picker.get_by_label("Provider", exact=True).click()
    picker.get_by_role("option", name="ComicVine API").click()
    picker.get_by_role("button", name="Search provider").click()
    picker.get_by_role("button", name="Review chapters").click()
    review = page.get_by_role("dialog", name="Review provider link")
    expect(
        review.get_by_role("status").filter(has_text="Loading provider chapters")
    ).to_be_visible()
    release.set()
    expect(
        review.get_by_role("region", name="Provider chapter preview").get_by_role("listitem")
    ).to_have_count(120)
    review.get_by_role("button", name="Link Comic Vine").click()
    expect(review).to_be_hidden()
    expect(card.locator("[data-provider-row] .pill-success")).to_have_count(2)
    assert page.url == url


def test_edit_arc_metadata_cancels_draft_and_saves_only_changed_fields(
    authed_page, seeded_server, review_arc
):
    page = authed_page
    arc_id, _, _ = review_arc
    page.goto(f"{seeded_server}/story-arcs/{arc_id}")
    opener = page.get_by_role("region", name="Metadata Sources").get_by_role(
        "button", name="Edit metadata"
    )
    opener.click()
    dialog = page.get_by_role("dialog", name="Edit Story Arc metadata")
    title = dialog.get_by_label("Title", exact=True)
    save = dialog.get_by_role("button", name="Save changes")
    expect(title).to_have_value("Long provider review")
    expect(save).to_be_disabled()
    title.fill("Unsaved change")
    dialog.get_by_role("button", name="Cancel").click()
    expect(opener).to_be_focused()
    opener.click()
    expect(title).to_have_value("Long provider review")
    dialog.get_by_label("Publisher", exact=True).fill("Lab imprint")
    save.click()
    expect(page.get_by_text("Story Arc metadata saved.", exact=True)).to_be_visible()
    opener.click()
    expect(dialog.get_by_label("Publisher", exact=True)).to_have_value("Lab imprint")
    expect(dialog.get_by_text("Protected from refresh", exact=True)).to_have_count(1)
    expect(save).to_be_disabled()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_native_arc_modals_match_standard_backdrop(authed_page, seeded_server, review_arc, theme):
    page = authed_page
    arc_id, release, _ = review_arc
    release.set()
    page.goto(f"{seeded_server}/story-arcs/{arc_id}")
    page.evaluate("theme => applyTheme(theme)", theme)
    style = """(el, pseudo) => {
        const s = getComputedStyle(el, pseudo);
        return [s.backgroundColor, s.backdropFilter];
    }"""
    reference = page.locator(".modal-backdrop").first.evaluate(style)
    assert reference[0].startswith("rgba(") and reference[1].startswith("blur(")
    for action in (
        "Link provider",
        "Delete Story Arc",
        "Review chapter changes",
        "Preview order changes",
    ):
        opener = page.get_by_role("button", name=action, exact=True)
        opener.click()
        dialog = page.locator("dialog:modal")
        expect(dialog).to_be_visible()
        assert dialog.evaluate(style, "::backdrop") == reference, action
        page.keyboard.press("Escape")
        expect(dialog).to_have_count(0)
        expect(opener).to_be_focused()


@pytest.mark.parametrize("width,height", [(1200, 900), (360, 640)])
def test_link_review_stays_on_arc_and_only_body_scrolls(
    authed_page, seeded_server, review_arc, width, height
):
    page = authed_page
    page.set_viewport_size({"width": width, "height": height})
    arc_id, release, _ = review_arc
    url = f"{seeded_server}/story-arcs/{arc_id}"
    page.goto(url)
    card = page.get_by_role("region", name="Metadata Sources", exact=True)
    expect(card.locator(".pill-success")).to_have_text("Linked")
    card.get_by_role("button", name="Link provider", exact=True).click()
    picker = page.get_by_role("dialog", name="Link metadata provider", exact=True)
    expect(picker.get_by_role("button", name="Review link")).to_be_visible()
    expect(picker.get_by_label("Story arc title")).to_have_value("Long provider review")
    check_provider_picker(picker, "Story arc title")
    picker.get_by_role("button", name="Cancel").click()
    opener = page.get_by_role("button", name="Review link", exact=True)
    dialog = page.get_by_role("dialog", name="Review provider link")
    held = []
    page.route("**/provider-links/*", lambda route: held.append(route))
    opener.click()
    loading = dialog.get_by_role("status").filter(has_text="Loading provider chapters")
    expect(loading).to_have_attribute("data-comicvine-search-loading-contract", "v1")
    expect(loading.locator("svg.animate-spin")).to_be_in_viewport()
    expect(dialog.get_by_role("button", name="Cancel")).to_be_in_viewport()
    held.pop().abort("failed")
    expect(dialog.get_by_role("alert")).to_contain_text("Could not confirm")
    expect(loading).to_be_hidden()
    dialog.get_by_role("button", name="Cancel").click()
    page.unroute("**/provider-links/*")
    opener.click()
    expect(loading.locator("svg.animate-spin")).to_be_in_viewport()
    release.set()
    body = dialog.get_by_role("region", name="Provider chapter preview")
    expect(body.get_by_role("listitem")).to_have_count(120)
    expect(loading).to_be_hidden()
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

    order_opener = page.get_by_role("button", name="Preview order changes")
    held = []
    page.route("**/publication-order*", lambda route: held.append(route))
    order_opener.click()
    order = page.get_by_role("dialog", name="Preview order changes")
    spinner = order.get_by_role("status").filter(has_text="Comparing chapter order")
    expect(spinner).to_have_attribute("data-comicvine-search-loading-contract", "v1")
    expect(spinner.locator("svg.animate-spin")).to_be_in_viewport()
    expect(spinner).to_contain_text(
        "Checking the provider's chapter order against your saved reading order."
    )
    expect(order.get_by_role("button", name="Cancel")).to_be_in_viewport()
    held.pop().continue_()
    order.get_by_role("link", name="ComicVine API listed order").click()
    expect(spinner.locator("svg.animate-spin")).to_be_in_viewport()
    held.pop().continue_()
    page.unroute("**/publication-order*")
    order_body = order.get_by_role("region", name="Order comparison")
    expect(order_body.get_by_role("listitem")).to_have_count(120)
    expect(spinner).to_be_hidden()
    close_order = order.locator("footer").get_by_role("button", name="Close", exact=True)
    before = close_order.bounding_box()
    assert order_body.evaluate("el => {el.scrollTop=el.scrollHeight; return el.scrollTop>0}")
    assert close_order.bounding_box() == before and page.url == url
    order.get_by_role("link", name="Metron publication order").click()
    expect(
        order_body.get_by_role("heading", name="Metron publication order: Long provider review")
    ).to_be_visible()
    close_order.click()
    expect(order_opener).to_be_focused()
    assert page.url == url
