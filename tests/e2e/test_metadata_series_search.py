"""Real Add Series controls retain selection, focus and exact provider identity."""

import io
import re
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image
from playwright.sync_api import expect

from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.schemas.metadata_sources import ProviderSeriesRead, SourceCapability
from pullbox.services.metadata_discovery import SourcePage, SourceRegistration
from pullbox.services.metadata_sources import SourceRuntime, default_policy
from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.test_source_series_add import preview

pytestmark = pytest.mark.e2e


def test_locg_collected_volume_preview(authed_page, seeded_server, monkeypatch):
    from pullbox.providers.metadata.locg import (
        CatalogPage,
        LocgDiscovery,
        Publication,
        PublicationPage,
        SeriesHit,
        SeriesPage,
    )
    from pullbox.ui import series_routes

    reader = AsyncMock()
    title = "Not Drunk Enough"
    reader.series.return_value = SeriesPage(
        items=(SeriesHit(id=139016, title=title, year=2017),), total=1
    )
    reader.standard_series.return_value = SeriesPage(items=(), total=0)
    books = tuple(
        Publication(id=key, title=f"{title} Vol. {n} GN TP", slug=f"not-drunk-enough-vol-{n}-gn-tp")
        for n, key in [(2, 7814027), (1, 6877596)]
    )
    reader.publications.return_value = PublicationPage(series_id=139016, items=books, total=2)
    reader.catalog.return_value = CatalogPage(series_id=139016, items=books, offset=0, lazy=True)
    reader.cached_thumbnail = Mock(return_value=None)
    discovery = LocgDiscovery(reader)
    monkeypatch.setattr(series_routes, "locg_reader", lambda request, source: discovery)
    page = authed_page
    page.goto(f"{seeded_server}/series/add")
    page.get_by_test_id("add-series-source-select").get_by_role("button").click()
    page.get_by_role("option", name="LOCG (experimental)", exact=True).click()
    search = page.get_by_test_id("add-series-search-input")
    search.fill(title)
    search.press("Enter")
    parent = page.locator("#metadata-result-locg-series-139016")
    parent.get_by_role("button", name="Add", exact=True).click()
    dialog = page.get_by_test_id("add-series-dialog")
    expect(dialog).to_contain_text("2 issues")
    expect(dialog).to_contain_text("Each numbered volume")
    expect(dialog).not_to_contain_text("collections and variants are excluded")
    expect(dialog.get_by_role("button", name="Add series", exact=True)).to_be_enabled()
    reader.issue_details.assert_not_awaited()


def test_locg_discovery_reviews_all_pages_before_explicit_add(
    authed_page, seeded_server, monkeypatch
):
    from pullbox.providers.metadata.locg import (
        CatalogPage,
        LocgDiscovery,
        Publication,
        PublicationPage,
        SeriesHit,
        SeriesPage,
    )
    from pullbox.ui import series_routes

    reader = AsyncMock()
    reader.spacing_remaining = 15
    reader.series.return_value = SeriesPage(
        items=(
            SeriesHit(id=109250, title="Wolverine: Origins", year=2006, cover_id=123),
            SeriesHit(id=109743, title="Wolverine", year=2003),
        ),
        total=2,
    )
    reader.standard_series.return_value = SeriesPage(
        items=(SeriesHit(id=109250, title="Wolverine: Origins", year=2006, issue_count=2),),
        total=1,
    )
    jpeg = io.BytesIO()
    Image.new("RGB", (60, 90)).save(jpeg, "JPEG")
    reader.thumbnail.return_value = jpeg.getvalue()
    reader.cached_thumbnail = Mock(return_value=jpeg.getvalue())
    reader.publications.return_value = PublicationPage(
        series_id=109250,
        items=(
            Publication(
                id=7529580, title="Wolverine: Origins Annual #1", year=2007, cover_id=7529580
            ),
            Publication(id=3838358, title="Wolverine: Origins Annual #1", variant_of=7529580),
            Publication(id=7626521, title="Wolverine: Origins Vol. 7: Romulus TP"),
            Publication(id=6295718, title="Wolverine: Origins Romulus HC"),
        ),
        total=4,
    )
    reader.catalog.side_effect = [
        CatalogPage(
            series_id=109250,
            offset=0,
            total=3,
            more=True,
            items=(
                Publication(id=123, title="Wolverine: Origins #2", year=2006),
                Publication(id=789, title="Hidden variant", variant_of=456),
            ),
        ),
        CatalogPage(
            series_id=109250,
            offset=2,
            total=3,
            items=(Publication(id=456, title="Wolverine: Origins #1", year=2006),),
        ),
        CatalogPage(
            series_id=109743,
            offset=0,
            total=201,
            items=tuple(Publication(id=i, title=f"Wolverine #{i}") for i in range(1, 202)),
        ),
    ]
    discovery = LocgDiscovery(reader)
    monkeypatch.setattr(series_routes, "locg_reader", lambda request, source: discovery)
    page = authed_page
    page.goto(f"{seeded_server}/series/add")
    source = page.get_by_test_id("add-series-source-select")
    source.get_by_role("button").click()
    page.get_by_role("option", name="LOCG (experimental)", exact=True).click()
    expect(source).to_have_attribute("data-dropdown-value", "locg")
    search = page.get_by_test_id("add-series-search-input")
    search.fill("Wolverine: Origins")
    expect(page.get_by_test_id("add-series-preview-notice")).to_be_visible()
    reader.series.assert_not_awaited()
    reader.standard_series.assert_not_awaited()
    search.press("Enter")
    cards = page.get_by_test_id("add-series-result-card")
    expect(cards).to_have_count(5)
    parent = page.locator("#metadata-result-locg-series-109250")
    expect(parent).to_contain_text("2 issues")
    expect(parent.locator("img")).to_have_attribute("src", "/htmx/series/locg-cover/123")
    expect(parent.locator("img")).to_have_js_property("naturalWidth", 60)
    reader.standard_series.assert_awaited_once_with("Wolverine: Origins")
    reader.catalog.assert_not_awaited()
    reader.publications.assert_awaited_once_with("", 109250)
    expect(page.locator("#add-series-count-total")).to_have_text("5")
    expect(page.locator("#add-series-count-shown")).to_have_text("5")
    expect(page.locator("[data-add-series-trigger]")).to_have_count(5)
    expect(page.get_by_role("button", name="Preview issues")).to_have_count(0)
    expect(page.get_by_role("button", name="Show editions")).to_have_count(0)
    year = page.get_by_test_id("result-year-filter").get_by_role("button")
    year.click()
    page.get_by_role("option", name="2007", exact=True).click()
    expect(cards).to_have_count(1)
    expect(cards.first).to_contain_text("Annual #1")
    expect(page.locator("#add-series-count-total")).to_have_text("1")
    expect(page).to_have_url(re.compile("result_year=2007"))
    page.get_by_test_id("add-series-sort-select").get_by_role("button").click()
    page.get_by_role("option", name="Title A-Z", exact=True).click()
    expect(page).to_have_url(re.compile("sort=title"))
    expect(cards).to_have_count(1)
    year.click()
    page.get_by_role("option", name="All years", exact=True).click()
    expect(cards).to_have_count(5)
    reader.series.assert_awaited_once()
    reader.publications.assert_awaited_once()
    expect(cards.first).to_contain_text("Wolverine (2003)")
    annual = page.locator("#metadata-result-locg-publication-7529580")
    expect(annual).to_contain_text("1 issue")
    annual.scroll_into_view_if_needed()
    expect(annual.locator("img")).to_have_attribute("src", "/htmx/series/locg-cover/7529580")
    reader.standard_series.assert_awaited_once()
    series = page.locator("#metadata-result-locg-series-109250")
    dialog = page.get_by_test_id("add-series-dialog")
    confirm = dialog.get_by_role("button", name="Add series", exact=True)
    annual.get_by_role("button", name="Add", exact=True).click()
    expect(dialog).to_contain_text("1 issue")
    preview_art = dialog.get_by_test_id("add-series-preview-cover")
    expect(preview_art).to_have_attribute("src", "/htmx/series/locg-cover/7529580")
    expect(preview_art).to_have_js_property("naturalWidth", 60)
    expect(confirm).to_be_enabled()
    expect(dialog).not_to_contain_text("Annuals, collections and variants are excluded")
    confirm.click()
    expect(annual.get_by_test_id("add-series-existing-title-link")).to_be_visible()
    reader.cached_thumbnail.assert_called_once_with(7529580)
    reader.catalog.assert_not_awaited()
    series.get_by_role("button", name="Add", exact=True).click()
    expect(dialog).to_contain_text("2 of 3 catalog entries")
    dialog.get_by_role("button", name="Pause catalog").click()
    expect(confirm).to_be_disabled()
    reader.catalog.assert_awaited_once_with(109250, 0)
    dialog.get_by_role("button", name="Resume catalog").click()
    expect(dialog).to_contain_text("2 issues")
    expect(preview_art).to_have_attribute("src", "/htmx/series/locg-cover/123")
    expect(confirm).to_be_enabled()
    assert [call.args for call in reader.catalog.await_args_list] == [(109250, 0), (109250, 2)]
    dialog.get_by_role("button", name="Cancel", exact=True).click()
    expect(series.get_by_role("button", name="Add", exact=True)).to_be_focused()
    run = page.locator("#metadata-result-locg-series-109743")
    run.get_by_role("button", name="Add", exact=True).click()
    expect(dialog).to_contain_text("201 issues")
    expect(preview_art).not_to_be_visible()
    expect(dialog).to_contain_text("LOCG (experimental)")
    expect(dialog).to_contain_text("Issue details")
    with page.expect_response("**/htmx/series/locg-add") as added:
        confirm.click()
    assert added.value.status == 201
    expect(run.get_by_test_id("add-series-existing-title-link")).to_be_visible()
    expect(page.get_by_test_id("add-series-existing-title-link")).to_have_count(2)
    run.get_by_test_id("add-series-existing-title-link").click()
    expect(page).to_have_title(re.compile("^Wolverine"))
    expect(page.get_by_test_id("series-metadata-links")).to_contain_text("LOCG 109743")
    page.get_by_role("link", name="#201", exact=True).click()
    expect(page.get_by_test_id("issue-metadata-links")).to_contain_text("LOCG 201")
    assert reader.catalog.await_count == 3
    reader.catalog.assert_awaited_with(109743, 0)
    reader.series.assert_awaited_once()
    reader.publications.assert_awaited_once_with("", 109250)


@pytest.mark.parametrize("on_cache_hit", [False, True], ids=["search", "reload"])
def test_add_preview_uses_api_match_when_preferred_offline_catalog_changes(
    authed_page, seeded_server, tmp_path, monkeypatch, on_cache_hit
):
    from pullbox.providers.metadata import sources
    from pullbox.providers.metadata.gcd_local import GcdLocalSource
    from pullbox.providers.metadata.gcd_local_database import validate_candidate
    from pullbox.ui import series_routes
    from tests.api.test_gcd_local import gcd_dump
    from tests.e2e.conftest import _run_async_blocking

    local, api = Source.GCD_LOCAL, Source.GCD_API_V2
    path = gcd_dump(tmp_path / "catalog.db")
    snapshot = _run_async_blocking(validate_candidate(str(path)))
    settings = series_routes.get_settings().model_copy(update={"metadata_gcd_api_v2_enabled": True})
    monkeypatch.setattr(series_routes, "get_settings", lambda: settings)
    runtime = [
        SourceRuntime(
            default_policy(source).model_copy(update={"enabled": True, "priority": rank}),
            gcd_snapshot=snapshot if source is local else None,
        )
        for rank, source in enumerate((local, api))
    ]
    monkeypatch.setattr(series_routes, "load_source_runtime", AsyncMock(return_value=runtime))

    calls = []
    local_search = GcdLocalSource.search

    async def replaced(self, query, offset):
        result = await local_search(self, query, offset)
        assert "2999" in {row.external_id for row in result.results}
        calls.append(local)
        if not on_cache_hit:
            path.rename(path.with_suffix(".retired"))
        return result

    monkeypatch.setattr(GcdLocalSource, "search", replaced)

    class Api:
        async def search(self, query, offset):
            calls.append(api)
            return SourcePage(
                [
                    ProviderSeriesRead(
                        source=api,
                        identity_namespace=api.identity_namespace,
                        external_id="2999",
                        title="Swamp Thing from the API",
                    )
                ],
                total=1,
            )

        async def close(self):
            pass

    registrations = sources.metadata_sources()
    registrations[api] = SourceRegistration(
        frozenset({SourceCapability.SERIES_SEARCH}), lambda runtime: Api()
    )
    monkeypatch.setattr(sources, "metadata_sources", lambda: registrations)
    page = authed_page
    page.route(
        "**/api/v1/metadata/gcd/series/*/thumbnail?*", lambda route: route.fulfill(status=404)
    )
    page.route(
        "**/api/v1/metadata/series/preview",
        lambda route: route.fulfill(json=preview(api.value, "2999")),
    )
    page.goto(f"{seeded_server}/series/add?q=Swamp+Thing")
    card = page.get_by_test_id("add-series-result-card")
    if on_cache_hit:
        page.set_viewport_size({"width": 320, "height": 820})
        expect(card.get_by_test_id("add-series-result-title")).to_have_text("Swamp Thing (1985)")
        expect(card.get_by_text("Same catalog ID in GCD API", exact=True)).to_be_visible()
        assert card.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        expect(card.get_by_role("button", name="Add", exact=True)).to_have_attribute(
            "data-series-source", "gcd_local"
        )
        original_token = GcdLocalSource.cache_token

        async def retire_after_key(self):
            token = await original_token(self)
            path.rename(path.with_suffix(".retired"))
            return token

        monkeypatch.setattr(GcdLocalSource, "cache_token", retire_after_key)
        page.reload()
    expect(card).to_have_count(1)
    expect(card.get_by_test_id("add-series-result-title")).to_have_text("Swamp Thing from the API")
    expect(card).not_to_contain_text("Same catalog ID")
    expect(page.get_by_test_id("add-series-source-outcomes")).to_contain_text(
        "GCD local: validate the GCD database path in Metadata settings."
    )
    with page.expect_request("**/api/v1/metadata/series/preview") as requested:
        card.get_by_role("button", name="Add", exact=True).click()
    payload = requested.value.post_data_json
    assert (payload["source"], payload["external_id"]) == (api.value, "2999")
    expect(page.get_by_test_id("add-series-dialog")).to_be_visible()
    assert sorted(calls) == sorted([api, local])


@pytest.fixture
def metron_search(monkeypatch, request):
    from pullbox.providers.metadata import sources
    from pullbox.ui import series_routes

    source = getattr(request, "param", Source.METRON_API)
    if source is Source.GCD_API_V2:
        settings = series_routes.get_settings().model_copy(
            update={"metadata_gcd_api_v2_enabled": True}
        )
        monkeypatch.setattr(series_routes, "get_settings", lambda: settings)
    calls = []

    class Adapter:
        async def search(self, query, offset):
            calls.append((query.query, offset, query.search_mode))
            rows = [
                ProviderSeriesRead(
                    source=source,
                    identity_namespace=source.identity_namespace,
                    external_id=str(index),
                    title=f"Search example {index:02}",
                    year_start=2024,
                    publisher="Test publisher",
                    issue_count=12,
                    resource_url=None,
                )
                for index in range(1, 46)
            ]
            stop = offset + query.limit_per_source
            return SourcePage(
                rows[offset:stop], total=len(rows), next_offset=stop if stop < len(rows) else None
            )

        async def close(self):
            pass

    registrations = sources.metadata_sources()
    registrations[source] = SourceRegistration(
        frozenset({SourceCapability.SERIES_SEARCH}), lambda runtime: Adapter()
    )
    monkeypatch.setattr(sources, "metadata_sources", lambda: registrations)
    monkeypatch.setattr(
        series_routes,
        "load_source_runtime",
        AsyncMock(
            return_value=[
                SourceRuntime(default_policy(source).model_copy(update={"enabled": True})),
                SourceRuntime(default_policy(Source.COMICVINE_API)),
            ]
        ),
    )
    return calls


@pytest.mark.parametrize("metron_search", [Source.GCD_API_V2, Source.GCD_LOCAL], indirect=True)
def test_gcd_result_artwork_is_local_and_optional(
    authed_page, seeded_server, metron_search, request
):
    source = request.node.callspec.params["metron_search"]
    page = authed_page
    pixel = io.BytesIO()
    Image.new("RGB", (2, 3)).save(pixel, format="JPEG")
    paths = []

    def thumbnail(route):
        paths.append(route.request.url)
        if "/1/thumbnail?" in route.request.url:
            route.fulfill(content_type="image/jpeg", body=pixel.getvalue())
        else:
            route.fulfill(status=404)

    page.route("**/api/v1/metadata/gcd/series/*/thumbnail?*", thumbnail)
    page.goto(
        f"{seeded_server}/series/add?q=Artwork+{source.value}&source={source.value}&sort=title"
    )
    cards = page.get_by_test_id("add-series-result-card")
    expect(cards).to_have_count(20)
    if source is Source.GCD_LOCAL:
        expect(cards.first.locator(".add-series-result-cover-empty")).to_be_visible()
        expect(cards.locator("[data-metadata-series-cover]")).to_have_count(0)
        assert not paths
        return
    expect(cards.first.locator("[data-metadata-series-cover]")).to_be_visible()
    expect(cards.nth(1).locator("[data-cover-state]")).to_have_attribute(
        "data-cover-state", "unavailable"
    )
    expect(cards.nth(1).get_by_role("button", name="Add", exact=True)).to_be_enabled()
    assert 0 < len(paths) < 20 and all(path.startswith(seeded_server) for path in paths)


def test_add_from_missing_provider_chapter_returns_only_after_success(
    authed_page, seeded_server, metron_search
):
    from sqlalchemy import delete

    from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace
    from pullbox.core.metadata_identity_state import IdentityVerificationState
    from pullbox.database import get_session_factory
    from pullbox.models.issue import Issue
    from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
    from pullbox.models.series import Series
    from pullbox.models.story_arc import StoryArc, StoryArcSourceKind
    from pullbox.services.story_arc_service import StoryArcService

    async def seed():
        async with get_session_factory().begin() as db:
            service = StoryArcService()
            arc = await service.create(db, name="Disposable provider chapter")
            member = await service.add_membership(
                db,
                arc.id,
                issue_id=None,
                sequence_number=1,
                source_issue_number_text="1",
                source_kind=StoryArcSourceKind.PROVIDER,
            )
            member.source_issue_id, member.source_series_id = "41318", "1"
            member.source_series_name = "Search example"
            member.evidence = {"provider": "metron"}
            sibling = await service.add_membership(
                db,
                arc.id,
                issue_id=None,
                sequence_number=2,
                source_issue_number_text="2",
                source_kind=StoryArcSourceKind.PROVIDER,
            )
            sibling.source_issue_id, sibling.source_series_id = "41319", "1"
            sibling.source_series_name = member.source_series_name
            sibling.evidence = {"provider": "metron"}
            return arc.id, member.id, sibling.id

    async def install_verified_series():
        async with get_session_factory().begin() as db:
            series = Series(title="Disposable chapter matches", sort_title="disposable")
            db.add(series)
            await db.flush()
            claim = dict(
                identity_namespace=IdentityNamespace.METRON,
                verification_state=IdentityVerificationState.VERIFIED,
                evidence_kind=IdentityEvidenceKind.PROVIDER_RESULT,
            )
            db.add(SeriesExternalIdentity(series_id=series.id, external_id="1", **claim))
            for number, key in enumerate(("41318", "41319"), 1):
                issue = Issue(series_id=series.id, issue_number=number)
                db.add(issue)
                await db.flush()
                db.add(IssueExternalIdentity(issue_id=issue.id, external_id=key, **claim))
            return series.id

    series_id = None

    async def cleanup(arc_id):
        async with get_session_factory().begin() as db:
            await db.execute(delete(StoryArc).where(StoryArc.id == arc_id))
            if series_id:
                await db.execute(delete(Series).where(Series.id == series_id))

    arc_id, mid, other = seeded_server.run_on_server(seed())
    page = authed_page
    try:
        page.route(
            "**/api/v1/metadata/series/preview",
            lambda route: route.fulfill(json=preview(identifier="1")),
        )
        page.route(
            "**/api/v1/metadata/series/issues",
            lambda route: route.fulfill(json={"status": "unavailable"}),
        )
        page.route(
            "**/api/v1/series",
            lambda route: route.fulfill(status=201, json={"id": 202, "title": "Fixture"}),
        )
        page.goto(f"{seeded_server}/story-arcs/{arc_id}")
        page.get_by_test_id(f"story-arc-membership-review-toggle-{mid}").click()
        page.get_by_role("link", name="Add series and return").click()
        back = f"{seeded_server}/story-arcs/{arc_id}/memberships/{mid}/exact-matches"
        expect(page.get_by_role("link", name="Return to chapter")).to_have_attribute(
            "href", back.removeprefix(seeded_server)
        )
        page.get_by_test_id("add-series-result-card").first.get_by_role(
            "button", name="Add", exact=True
        ).click()
        expect(page.get_by_test_id("add-series-dialog")).to_be_visible()
        series_id = seeded_server.run_on_server(install_verified_series())
        page.get_by_role("button", name="Add series", exact=True).click()
        panel = page.get_by_test_id(f"story-arc-membership-review-panel-{mid}")
        expect(page).to_have_url(re.compile(rf"/story-arcs/{arc_id}\?.*review_member={mid}#"))
        link = panel.get_by_role("button", name="Link 2 exact matches")
        expect(link).to_be_visible()
        expect(panel.get_by_text("Chapter 2", exact=True)).to_be_visible()
        toggle = page.get_by_test_id(f"story-arc-membership-review-toggle-{mid}")
        toggle.click()
        expect(panel).not_to_be_visible()
        for chapter in (mid, other):
            expect(page.locator(f"#story-arc-membership-{chapter}")).to_have_attribute(
                "data-resolution-state", "missing"
            )
        toggle.click()
        expect(panel.get_by_role("searchbox")).to_have_count(0)
        expect(panel.get_by_text("Resolve by known issue ID")).to_have_count(0)
        page.evaluate("window.inlineReviewMarker = true")
        link.click()
        for chapter in (mid, other):
            expect(page.locator(f"#story-arc-membership-{chapter}")).to_have_attribute(
                "data-resolution-state", "resolved"
            )
        assert page.evaluate("window.inlineReviewMarker === true")
    finally:
        seeded_server.run_on_server(cleanup(arc_id))


@pytest.mark.parametrize("metron_search", [Source.GCD_API_V2], indirect=True)
def test_scrolling_past_queued_covers_defers_lookup_until_visible_again(
    authed_page, seeded_server, metron_search
):
    page = authed_page
    lookups = []
    held = []

    def thumbnail(route):
        lookups.append(route.request.url.split("/thumbnail?")[0].rsplit("/", 1)[1])
        if len(lookups) == 1:
            held.append(route)
        else:
            route.fulfill(status=404)

    pattern = "**/api/v1/metadata/gcd/series/*/thumbnail?*"
    page.route(pattern, thumbnail)
    with page.expect_request(pattern):
        page.goto(
            f"{seeded_server}/series/add?q=Scrolling+covers&source=gcd_api_v2&sort=title",
            wait_until="domcontentloaded",
        )
    covers = page.get_by_test_id("add-series-result-card").locator("[data-cover-series-id]")
    expect(covers).to_have_count(20)
    first_lookup = lookups[0]
    skipped = covers.first if first_lookup != "1" else covers.nth(1)
    skipped_id = skipped.get_attribute("data-cover-series-id")
    try:
        expect(skipped).to_be_in_viewport()
        covers.last.scroll_into_view_if_needed()
        expect(covers.last).to_be_in_viewport()
        expect(skipped).not_to_be_in_viewport()
        assert lookups == [first_lookup]
    finally:
        held.pop().fulfill(status=404)
    expect(covers.last).to_have_attribute("data-cover-state", "unavailable")
    assert skipped_id not in lookups

    skipped.scroll_into_view_if_needed()
    expect(skipped).to_have_attribute("data-cover-state", "unavailable")
    assert lookups.count(skipped_id) == 1
    assert lookups.count(first_lookup) == 1


def test_uninstalled_comicvine_catalog_points_to_download_not_credentials(
    authed_page, seeded_server
):
    page = authed_page
    page.goto(f"{seeded_server}/series/add?q=Missing+Catalog&source=comicvine_local")
    notices = page.get_by_test_id("add-series-source-outcomes")
    expect(notices).to_contain_text("download the local catalog in Metadata settings")
    expect(notices).not_to_contain_text("credentials")
    expect(page.get_by_test_id("add-series-empty-state")).not_to_be_visible()


def test_source_switch_does_not_name_the_previous_provider_while_loading(
    authed_page, seeded_server, metron_search
):
    page = authed_page
    page.goto(f"{seeded_server}/series/add?q=Swamp+Thing&source=comicvine_api")
    pending = []
    page.route("**/series/add?**source=metron_api**", lambda route: pending.append(route))
    try:
        page.get_by_test_id("add-series-source-select").get_by_role("button").click()
        page.get_by_role("option", name="Metron", exact=True).click()
        loader = page.locator("#add-series-results-loading")
        expect(loader).to_be_visible()
        expect(loader).to_contain_text("Searching metadata sources")
        expect(loader).not_to_contain_text("ComicVine API")
    finally:
        for route in pending:
            route.abort()
        page.unroute("**/series/add?**source=metron_api**")


def test_partial_empty_preview_can_still_open_working_full_results(
    authed_page, seeded_server, monkeypatch
):
    from pullbox.schemas.metadata_sources import SeriesDiscoveryRead, SourceOutcome
    from pullbox.ui import series_routes

    outcomes = [
        SourceOutcome(source=Source.GCD_LOCAL, status="empty"),
        SourceOutcome(source=Source.METRON_API, status="timeout", retry_after_seconds=3),
    ]
    snapshots = AsyncMock(
        side_effect=[
            SeriesDiscoveryRead(results=[], sources=outcomes),
            SeriesDiscoveryRead(
                results=[
                    ProviderSeriesRead(
                        source=Source.METRON_API,
                        identity_namespace="metron",
                        external_id="42",
                        title="Recovered series",
                    )
                ],
                sources=[SourceOutcome(source=Source.METRON_API, status="ok")],
            ),
        ]
    )
    monkeypatch.setattr(series_routes, "search_snapshot", snapshots)
    page = authed_page
    page.goto(f"{seeded_server}/series/add?q=Partial+catalog&search_mode=preview")
    results = page.get_by_test_id("add-series-results")
    expect(results.get_by_role("alert")).to_contain_text(
        "No matches from the sources that responded"
    )
    expect(results.get_by_role("status").filter(has_text="Metron:")).to_contain_text("3 seconds")
    expect(results).not_to_contain_text("No matches returned")
    results.get_by_role("link", name="Search all results").click()
    match = results.get_by_test_id("add-series-result-card")
    expect(match).to_contain_text("Recovered series")
    expect(match.get_by_role("button", name="Add", exact=True)).to_be_enabled()
    expect(results.get_by_role("alert")).not_to_be_visible()
    assert [call.args[0].search_mode for call in snapshots.await_args_list] == ["preview", "full"]


def test_unavailable_source_can_be_switched_without_changing_the_title(
    authed_page, seeded_server, metron_search, browser_name
):
    page = authed_page
    query = f"Unavailable-source-{browser_name}"
    page.goto(f"{seeded_server}/series/add?q={query}&source=comicvine_api")
    expect(page.get_by_test_id("add-series-results")).to_contain_text(
        "No metadata source completed this search"
    )
    expect(page.get_by_test_id("add-series-source-outcomes")).to_contain_text(
        "ComicVine API: needs credentials"
    )
    assert not metron_search
    page.get_by_test_id("add-series-source-select").get_by_role("button").click()
    page.get_by_role("option", name="Metron", exact=True).click()
    expect(
        page.get_by_test_id("add-series-result-card").first.get_by_role(
            "button", name="Add", exact=True
        )
    ).to_be_enabled()
    expect(page.get_by_test_id("add-series-results")).not_to_contain_text(
        "No metadata source completed"
    )
    assert metron_search[0][0] == query


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 1280), ("light", 320)])
def test_metron_covers_load_after_results_and_continue_into_preview(
    authed_page, seeded_server, metron_search, browser_name, theme, width
):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 900})
    cover = "https://static.metron.cloud/media/issue/search-cover.png"
    pixel = io.BytesIO()
    Image.new("RGB", (1, 1), "blue").save(pixel, format="PNG")
    page.route(cover, lambda route: route.fulfill(content_type="image/png", body=pixel.getvalue()))
    calls, held = [], []

    def artwork(route):
        calls.append(route.request.post_data_json)
        if len(calls) == 1:
            held.append(route)
        else:
            route.fulfill(
                json={
                    "status": "ok",
                    "series_cover_url": cover if calls[-1]["external_id"] == "1" else None,
                }
            )

    result = preview(identifier="1")
    result["series"]["data"]["image_url"] = cover
    page.route("**/api/v1/metadata/series/issues", artwork)
    page.route("**/api/v1/metadata/series/preview", lambda route: route.fulfill(json=result))
    page.goto(
        f"{seeded_server}/series/add?q=Artwork+{browser_name}+{theme}+{width}&source=metron_api&sort=title"
    )
    page.evaluate("theme => applyTheme(theme)", theme)
    cards = page.get_by_test_id("add-series-result-card")
    expect(cards).to_have_count(20)
    first = cards.first
    try:
        expect(page.locator('[data-cover-state="loading"]')).to_have_count(1)
        assert len(calls) == 1
        assert calls[0] == {
            "source": "metron_api",
            "external_id": calls[0]["external_id"],
            "source_revision": 0,
            "page": 1,
        }
        expect(page.get_by_test_id("add-series-search-input")).to_be_enabled()
        held.pop().fulfill(json={"status": "ok", "series_cover_url": cover})
        image = first.locator("[data-metadata-series-cover]")
        expect(image).to_be_visible()
        expect(image).to_have_attribute("src", cover)
        page.wait_for_function(
            "document.querySelector('[data-metadata-series-cover]').naturalWidth === 1"
        )
        first.get_by_role("button", name="Add", exact=True).click()
        dialog = page.get_by_test_id("add-series-dialog")
        expect(dialog.get_by_test_id("add-series-preview-cover")).to_have_attribute("src", cover)
        expect(dialog.get_by_role("button", name="Add series", exact=True)).to_be_enabled()
        assert dialog.evaluate("""el => {
            const cover = el.querySelector('.add-series-result-cover').getBoundingClientRect();
            const title = el.querySelector('#add-series-dialog-title').getBoundingClientRect();
            return title.left - cover.right >= 12 && el.scrollWidth <= el.clientWidth + 1;
        }""")
        assert_no_axe_violations(
            page, name=f"metron-cover-{theme}-{width}", include=["#add-series-app"]
        )
        dialog.screenshot(
            path=f"output/playwright/metron-cover-{browser_name}-{theme}-{width}.png",
            animations="disabled",
        )
        assert all(call["page"] == 1 for call in calls)
        assert len(calls) < 20
    finally:
        for route in held:
            route.abort()
        page.unroute("**/api/v1/metadata/series/issues")


@pytest.mark.parametrize("outcome", ["missing", "unsafe", "unavailable"])
def test_optional_cover_failure_keeps_placeholder_and_add_usable(
    authed_page, seeded_server, metron_search, browser_name, outcome
):
    page = authed_page
    page.set_viewport_size({"width": 1280, "height": 900})
    page.route(
        "**/api/v1/metadata/series/issues",
        lambda route: route.fulfill(
            status=503 if outcome == "unavailable" else 200,
            json={
                "status": "ok",
                "series_cover_url": "https://127.0.0.1/private" if outcome == "unsafe" else None,
            },
        ),
    )
    page.route(
        "**/api/v1/metadata/series/preview",
        lambda route: route.fulfill(json=preview(identifier="1")),
    )
    page.goto(f"{seeded_server}/series/add?q=Cover+{outcome}+{browser_name}&source=metron_api")
    first = page.get_by_test_id("add-series-result-card").first
    expect(first.locator("[data-cover-state]")).to_have_attribute("data-cover-state", "unavailable")
    expect(first.locator(".add-series-result-cover-empty")).to_be_visible()
    assert first.locator("[data-metadata-series-cover]").get_attribute("src") is None
    first.get_by_role("button", name="Add", exact=True).click()
    expect(page.get_by_role("button", name="Add series", exact=True)).to_be_enabled()


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 1280), ("light", 320)])
def test_source_picker_pagination_and_result_action(
    authed_page, seeded_server, monkeypatch, metron_search, theme, width, browser_name
):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 900})
    page.emulate_media(reduced_motion="reduce")
    query = f"Search example {browser_name} {theme} {width}"
    page.goto(f"{seeded_server}/series/add?q={query}&sort=title")
    page.evaluate("theme => applyTheme(theme)", theme)
    expect(page.get_by_test_id("add-series-result-card")).to_have_count(20)
    expect(page.get_by_test_id("add-series-source-outcomes")).to_contain_text(
        "ComicVine API: needs credentials"
    )
    source = page.get_by_test_id("add-series-source-select")
    source.get_by_role("button").click()
    page.get_by_role("option", name="Metron", exact=True).click()
    expect(source).to_have_attribute("data-dropdown-value", "metron_api")
    expect(page.get_by_test_id("add-series-source-outcomes")).to_have_count(0)
    assert len(metron_search) == 2
    page.get_by_test_id("series-pagination-next").click()
    expect(page.get_by_test_id("add-series-result-title").first).to_have_text(
        "Search example 21 (2024)"
    )
    assert "source=metron_api" in page.url
    assert len(metron_search) == 2
    assert page.locator("#content").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    requests = []

    def respond(route):
        requests.append(route.request.post_data_json)
        route.fulfill(json=preview(identifier="21"))

    page.route("**/api/v1/metadata/series/preview", respond)
    trigger = page.locator('[data-add-series-trigger="true"]').first
    trigger.focus()
    page.keyboard.press("Enter")
    expect(page.get_by_role("button", name="Add series", exact=True)).to_be_enabled()
    assert requests[0]["source"] == "metron_api" and requests[0]["external_id"] == "21"
    page.keyboard.press("Escape")
    expect(trigger).to_be_focused()
    assert_no_axe_violations(
        page, name=f"metadata-search-{theme}-{width}", include=["#add-series-app"]
    )
    page.locator("#content").screenshot(
        path=f"output/playwright/metadata-search-{browser_name}-{theme}-{width}.png",
        animations="disabled",
    )
