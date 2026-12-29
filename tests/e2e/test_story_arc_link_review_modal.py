"""Review a long provider catalog on the arc without navigating or reordering it."""

import asyncio
from threading import Event
from unittest.mock import AsyncMock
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
from pullbox.schemas.metadata_sources import (
    ProviderStoryArcRead,
    SourceStatus,
    StoryArcDiscoveryRead,
    StoryArcSourceOutcome,
)
from pullbox.services.metadata_arc_catalog import fetch_source_arc_catalog
from pullbox.services.metadata_identity_review import record_identity_observation
from pullbox.services.story_arc_catalog_types import catalog_snapshot
from tests.e2e.pages.provider_link import (
    assert_metadata_card_layout,
    check_provider_picker,
    click_with_spinner,
)
from tests.e2e.story_arc_review_helpers import delay_review_binding, submit_review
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


def test_review_and_unlink_only_catalog_keeps_manual_link_picker(
    authed_page, seeded_server, review_arc
):
    arc_id, _, key = review_arc
    page = authed_page
    page.goto(f"{seeded_server}/story-arcs/{arc_id}")
    card = page.get_by_role("region", name="Metadata Sources", exact=True)
    unlink = card.get_by_role("button", name=f"Unlink Metron {key}")
    unlink.click()
    modal = page.get_by_role("dialog", name="Unlink metadata provider")
    expect(modal.get_by_text("Automatic chapter updates", exact=False)).to_be_visible()
    modal.get_by_role("button", name="Cancel").click()
    expect(unlink).to_be_focused()
    unlink.click()
    click_with_spinner(
        modal,
        modal.get_by_role("button", name="Unlink provider"),
        f"**/story-arcs/{arc_id}/unlink-provider/**",
        "Unlinking provider",
    )
    expect(card.get_by_text("No provider links or suggestions.")).to_be_visible()
    expect(unlink).to_have_count(0)
    card.get_by_role("button", name="Link provider", exact=True).click()
    picker = page.get_by_role("dialog", name="Link metadata provider", exact=True)
    expect(picker.get_by_role("button", name="Search provider")).to_be_visible()
    expect(picker.get_by_role("button", name="Review link")).to_have_count(0)


@pytest.mark.parametrize("review_arc", [False], indirect=True)
def test_search_then_review_and_link_without_a_suggestion(
    authed_page, seeded_server, review_arc, monkeypatch
):
    arc_id, release, key = review_arc
    page = authed_page

    source = MetadataSource.COMICVINE_API
    match = ProviderStoryArcRead(
        title="Matching arc",
        external_id=key,
        declared_issue_count=120,
        source=source,
        identity_namespace=source.identity_namespace,
        year_first_published=2016,
    )
    other = match.model_copy(
        update={
            "title": "The Earlier arc",
            "external_id": str(int(key) + 1),
            "year_first_published": 2006,
        }
    )
    search = AsyncMock(
        return_value=StoryArcDiscoveryRead(
            results=[match, other],
            sources=[StoryArcSourceOutcome(source=source, status=SourceStatus.OK)],
        )
    )
    monkeypatch.setattr("pullbox.ui.metadata_arc_search.collect_arc_candidates", search)
    page.goto(f"{seeded_server}/story-arcs/add?source=comicvine_api&q=Long+provider+review")
    cards = page.get_by_test_id("story-arc-result-card")
    expect(cards.first).to_contain_text("Matching arc")
    page.locator("#arc-result-sort").click()
    page.get_by_role("option", name="Title A-Z", exact=True).click()
    expect(cards.first).to_contain_text("The Earlier arc")
    page.get_by_test_id("result-year-filter").get_by_role("button").click()
    page.get_by_role("option", name="2016", exact=True).click()
    expect(cards).to_have_count(1)
    expect(cards.first).to_contain_text("Matching arc")
    url = f"{seeded_server}/story-arcs/{arc_id}"
    page.goto(url)
    card = page.get_by_role("region", name="Metadata Sources", exact=True)
    card.get_by_role("button", name="Link provider", exact=True).click()
    picker = page.get_by_role("dialog", name="Link metadata provider", exact=True)
    expect(picker.get_by_role("button", name="Review link")).to_have_count(0)
    picker.get_by_label("Provider", exact=True).click()
    picker.get_by_role("option", name="ComicVine API").click()
    picker.get_by_role("button", name="Search provider").click()
    expect(picker.get_by_role("listitem").first).to_contain_text("The Earlier arc")
    picker.get_by_test_id("result-year-filter").get_by_role("button").click()
    picker.get_by_role("option", name="2016", exact=True).click()
    expect(picker.get_by_role("listitem")).to_have_count(1)
    assert page.url == url
    search.assert_awaited_once()
    assert search.await_args.args[1].sources == [source]
    assert search.await_args.args[1].query == "Long provider review"
    expect(picker.get_by_role("link", name="Matching arc")).to_have_attribute(
        "href", f"https://comicvine.gamespot.com/story-arc/4045-{key}/"
    )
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
    assert_metadata_card_layout(card)
    assert page.url == url

    unlink = card.get_by_role("button", name=f"Unlink Comic Vine {key}")
    delay_review_binding(page)
    unlink.click()
    modal = page.get_by_role("dialog", name="Unlink metadata provider")
    expect(modal.get_by_text(f"Still linked: Metron {key}.")).to_be_visible()
    expect(modal.get_by_text("Automatic chapter updates", exact=False)).to_have_count(0)
    submit_review(modal.get_by_role("button", name="Unlink provider"), "provider")
    expect(modal).to_be_hidden()
    expect(card.get_by_role("button", name=f"Unlink Metron {key}")).to_be_visible()
    expect(unlink).to_have_count(0)
    card.get_by_role("button", name="Link provider", exact=True).click()
    expect(picker.get_by_role("button", name="Review link")).to_have_count(0)
    picker.get_by_role("button", name="Search provider").click()
    expect(picker.get_by_role("listitem")).to_have_count(2)
    picker.get_by_role("listitem").filter(has_text="Matching arc").get_by_role(
        "button", name="Review chapters"
    ).click()
    review.get_by_role("button", name="Link Comic Vine").click()
    expect(review).to_be_hidden()
    expect(unlink).to_be_visible()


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
    title = dialog.get_by_label("New Title", exact=True)
    save = dialog.get_by_role("button", name="Save changes")
    lock = dialog.get_by_role("button", name="Protect Title from refresh")
    undo = dialog.get_by_role("button", name="Undo Title value change")
    status = dialog.locator("footer").get_by_role("status")
    expect(title).to_have_value("Long provider review")
    expect(dialog.get_by_text("Saved source:", exact=False)).to_have_count(3)
    expect(save).to_be_disabled()
    title.fill("Unsaved change")
    lock.click()
    expect(title).to_be_disabled()
    expect(status).to_have_text("1 unsaved change")
    undo.click()
    expect(title).to_have_value("Long provider review")
    expect(title).to_be_disabled()
    expect(undo).to_be_disabled()
    page.keyboard.press("Escape")
    prompt = page.get_by_role("alertdialog", name="Discard unsaved changes?")
    expect(prompt.get_by_role("button", name="Keep editing")).to_be_focused()
    prompt.get_by_role("button", name="Keep editing").click()
    expect(title).to_be_disabled()
    expect(undo).to_be_disabled()
    dialog.get_by_role("button", name="Close", exact=True).click()
    prompt.get_by_role("button", name="Discard changes").click()
    expect(opener).to_be_focused()
    opener.click()
    expect(title).to_have_value("Long provider review")
    expect(title).to_be_enabled()
    publisher = dialog.get_by_label("New Publisher", exact=True)
    publisher.fill("Lab imprint")
    protect = dialog.get_by_role("button", name="Protect Description from refresh")
    protect.click()
    expect(status).to_have_text("2 unsaved changes")
    save.click()
    expect(page.get_by_text("Story Arc metadata saved.", exact=True)).to_be_visible()
    opener.click()
    expect(publisher).to_have_value("Lab imprint")
    expect(publisher).to_be_enabled()
    expect(dialog.get_by_text("Saved source: Custom")).to_be_visible()
    expect(dialog.get_by_label("New Description", exact=True)).to_be_disabled()
    expect(protect).to_have_attribute("aria-pressed", "true")
    expect(save).to_be_disabled()
    protect.click()
    expect(dialog.get_by_label("New Description", exact=True)).to_be_enabled()
    expect(status).to_have_text("1 unsaved change")


@pytest.mark.parametrize("width", [1200, 360])
def test_arc_editor_comparison_copies_only_the_selected_field(
    authed_page, seeded_server, review_arc, width
):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 640})
    arc_id, _, _ = review_arc
    methods = []

    def sources(route):
        methods.append(route.request.method)
        rows = (
            [{"source": "gcd_local", "label": "GCD Local", "values": {"title": "Local title"}}]
            if route.request.method == "GET"
            else [{"source": "metron_api", "label": "Metron", "values": {"title": "Other title"}}]
        )
        route.fulfill(json={"can_fetch": True, "sources": rows})

    page.route(f"**/story-arcs/{arc_id}/metadata-editor/sources", sources)
    page.goto(f"{seeded_server}/story-arcs/{arc_id}")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit Story Arc metadata")
    title = dialog.get_by_label("New Title")
    title.fill("Draft")
    description = dialog.get_by_label("New Description")
    description.fill("Keep my draft")
    compare = dialog.get_by_role("button", name="Compare Title sources")
    expect(compare).to_be_visible()
    assert methods == ["GET"]
    dialog.get_by_role("button", name="Fetch provider values").click()
    expect(dialog.get_by_text("Provider comparison finished.")).to_be_visible()
    expect(title).to_have_value("Draft")
    compare.click()
    expect(dialog.get_by_role("menuitem", name="GCD Local: Local title")).to_be_visible()
    dialog.get_by_role("menuitem", name="Metron: Other title").click()
    expect(title).to_have_value("Other title")
    expect(description).to_have_value("Keep my draft")
    expect(dialog.get_by_role("button", name="Protect Title from refresh")).to_have_attribute(
        "aria-pressed", "false"
    )
    assert methods == ["GET", "POST"]
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert dialog.locator("footer").bounding_box()["y"] < 640
    page.mouse.click(1, 1)
    page.get_by_role("button", name="Discard changes").click()
    expect(dialog).to_be_hidden()


@pytest.mark.parametrize(
    ("theme", "width"), [("light", 1280), ("dark", 1280), ("light", 390), ("dark", 320)]
)
def test_native_arc_modals_match_standard_backdrop(
    authed_page, seeded_server, review_arc, theme, width
):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 844})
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
    overflow = {}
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
        client, content = dialog.evaluate("el => [el.clientWidth, el.scrollWidth]")
        if content > client or client > width:
            overflow[action] = (client, content)
        page.keyboard.press("Escape")
        expect(dialog).to_have_count(0)
        expect(opener).to_be_focused()
    assert not overflow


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
    delay_review_binding(page)
    opener.click()
    submit_review(link, "provider", keyboard=width == 360)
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


def test_arc_notice_expires_and_is_not_replayed(authed_page, seeded_server, review_arc):
    page = authed_page
    page.clock.install()
    arc_id, _, _ = review_arc
    base = f"{seeded_server}/story-arcs/{arc_id}"
    url = f"{base}?notice=metadata-saved&page=1#linked-providers"
    page.goto(url)
    notice = page.get_by_text("Story Arc metadata saved.", exact=True)
    expect(notice).to_be_visible()
    expect(page).to_have_url(f"{base}?page=1#linked-providers", timeout=1500)
    page.clock.fast_forward(5100)
    expect(notice).to_be_hidden(timeout=1000)
    page.goto(url)
    expect(notice).to_be_visible()
    page.reload()
    expect(notice).to_be_hidden()
    page.goto(url)
    expect(notice).to_be_visible()
    page.goto(f"{seeded_server}/series/1")
    page.go_back()
    expect(page.get_by_test_id("story-arc-detail-page")).to_be_visible()
    expect(notice).to_be_hidden()


def test_descriptive_refresh_is_separate_from_chapter_review(
    authed_page, seeded_server, review_arc
):
    page = authed_page
    arc_id, _, _ = review_arc
    base = f"{seeded_server}/story-arcs/{arc_id}"
    page.goto(base)
    card = page.get_by_role("region", name="Metadata Sources", exact=True)
    for button in ("Edit metadata", "Link provider", "Refresh metadata"):
        expect(card.get_by_role("button", name=button, exact=True)).to_be_visible()
    calls = []

    def refresh(route):
        calls.append(route.request.method)
        route.fulfill(status=409, json={"detail": "No provider details. Check Metadata settings."})

    page.route(base + "/metadata-editor/refresh", refresh)
    card.get_by_role("button", name="Refresh metadata", exact=True).click()
    expect(card.get_by_text("No provider details. Check Metadata settings.")).to_be_visible()
    assert calls == ["POST"]
    assert page.url == base
    expect(
        page.locator(
            "#arc-chapter-review[open], #arc-order-review[open], #arc-provider-review[open]"
        )
    ).to_have_count(0)
