"""The actual Add Series page uses shared discovery, not a second provider path."""

import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.schemas.metadata_sources import (
    ProviderSeriesRead,
    ProviderStoryArcRead,
    SeriesDiscoveryRead,
    SourceOutcome,
    SourceStatus,
    StoryArcDiscoveryRead,
    StoryArcSourceOutcome,
)
from pullbox.services.metadata_discovery import MetadataSourceRegistry

sys.path.insert(0, str(Path(__file__).parents[1]))
pytest_plugins = ["conftest_security"]


def candidate(source, identifier, title):
    return ProviderSeriesRead(
        source=source,
        identity_namespace=source.identity_namespace,
        external_id=str(identifier),
        title=title,
        year_start=2024,
        issue_count=12,
    )


@pytest.fixture
def discovery(monkeypatch):
    monkeypatch.setattr(
        "pullbox.core.comicvine_key.get_comicvine_api_key",
        AsyncMock(side_effect=ValueError("No legacy discovery in this test")),
    )
    result = SeriesDiscoveryRead(
        results=[candidate(Source.METRON_API, 42, "Metron match")],
        sources=[
            SourceOutcome(source=Source.METRON_API, status=SourceStatus.OK),
            SourceOutcome(source=Source.COMICVINE_API, status=SourceStatus.TIMEOUT),
        ],
    )
    full = AsyncMock(return_value=result)
    quick = AsyncMock(return_value=result)
    monkeypatch.setattr(MetadataSourceRegistry, "discover_all", full)
    monkeypatch.setattr(MetadataSourceRegistry, "discover", quick)
    return full, quick


async def test_add_page_displays_source_control_partial_results_and_source_bound_add(
    authenticated_client, discovery
):
    response = await authenticated_client.get("/series/add?q=Example")
    assert response.status_code == 200
    assert 'data-testid="add-series-source-select"' in response.text
    assert "All enabled sources" in response.text
    assert "Metron match" in response.text
    assert 'data-series-source="metron_api"' in response.text
    assert 'data-series-external-id="42"' in response.text
    assert 'href="/api/v1/metadata/metron/series/42/page"' in response.text
    assert "ComicVine API: timed out" in response.text
    assert 'data-testid="add-series-source-outcomes"' in response.text
    assert "No online search was made" not in response.text
    query = discovery[0].await_args.args[0]
    assert query.sources is None and query.limit_per_source == 100
    assert query.search_mode == "full"
    discovery[1].assert_not_awaited()


async def test_result_title_opens_the_correct_provider_without_detail_requests(
    authenticated_client, discovery, monkeypatch
):
    import re

    detail = AsyncMock()
    monkeypatch.setattr(MetadataSourceRegistry, "series", detail)
    rows = [
        candidate(source, 42, "Same title")
        for source in (Source.COMICVINE_API, Source.GCD_LOCAL, Source.METRON_API)
    ]
    rows[2].resource_url = "https://metron.cloud/series/same-title-2026/"
    discovery[0].return_value.results = rows
    response = await authenticated_client.get("/series/add?q=Same+title")
    titles = re.findall(r'<h3 data-testid="add-series-result-title".*?</h3>', response.text, re.S)
    assert len(titles) == 3
    for url in (
        "https://comicvine.gamespot.com/volume/4050-42/",
        "https://www.comics.org/series/42/",
        rows[2].resource_url,
    ):
        assert any(
            f'href="{url}"' in title
            and 'target="_blank"' in title
            and 'rel="noopener noreferrer"' in title
            and 'hx-boost="false"' in title
            for title in titles
        )
    detail.assert_not_awaited()


async def test_result_shows_provider_volume_and_distinguishes_zero_issues_from_unknown(
    authenticated_client, discovery
):
    rows = []
    for number, volume, count in ((42, "1", 0), (43, "2", 1), (44, None, None)):
        row = candidate(Source.METRON_API, number, "Same title")
        rows.append(row.model_copy(update={"volume": volume, "issue_count": count}))
    discovery[0].return_value.results = rows
    response = await authenticated_client.get("/series/add?q=Same+title&source=metron_api")
    assert response.status_code == 200
    for row, expected in zip(
        rows, (("Volume 1", "0 issues"), ("Volume 2", "1 issue"), ()), strict=True
    ):
        card = response.text.split(f'id="metadata-result-metron-{row.external_id}"', 1)[1].split(
            "</article>", 1
        )[0]
        for label in expected:
            assert f">{label}</span>" in card
        if not expected:
            assert ">Volume " not in card and " issues</span>" not in card


async def test_pending_preview_requires_login(unauthenticated_client, sec_user, discovery):
    response = await unauthenticated_client.get(
        "/htmx/series/local-preview?q=Example", headers={"HX-Request": "true"}
    )
    assert response.status_code == 401
    discovery[1].assert_not_awaited()


async def test_pending_preview_cannot_select_remote_sources(authenticated_client, discovery):
    full, quick = discovery
    quick.return_value = SeriesDiscoveryRead(
        results=[candidate(Source.GCD_LOCAL, 42, "Local match")],
        sources=[SourceOutcome(source=Source.GCD_LOCAL, status=SourceStatus.OK)],
    )
    response = await authenticated_client.get(
        "/htmx/series/local-preview?q=Example&source=metron_api&search_mode=full&page=2"
    )
    assert response.status_code == 200
    assert 'data-series-source="gcd_local"' in response.text
    assert "hx-swap-oob" not in response.text
    query = quick.await_args.args[0]
    assert set(query.sources) == {Source.COMICVINE_LOCAL, Source.GCD_LOCAL}
    assert query.search_mode == "preview"
    full.assert_not_awaited()


async def test_pending_preview_does_not_announce_an_empty_final_result(
    authenticated_client, discovery
):
    discovery[1].return_value = SeriesDiscoveryRead(
        results=[], sources=[SourceOutcome(source=Source.GCD_LOCAL, status=SourceStatus.EMPTY)]
    )
    response = await authenticated_client.get("/htmx/series/local-preview?q=Example")
    assert response.status_code == 200
    assert response.text.strip() == ""


async def test_short_local_title_waits_for_explicit_submit_and_reads_only_one_page(
    authenticated_client, discovery
):
    full, quick = discovery
    quick.return_value = SeriesDiscoveryRead(
        results=[candidate(Source.GCD_LOCAL, 42, "It")],
        sources=[SourceOutcome(source=Source.GCD_LOCAL, status=SourceStatus.OK)],
    )
    url = "/htmx/series/local-preview?q=It"
    typed = await authenticated_client.get(url)
    assert typed.status_code == 200 and not typed.text.strip()
    quick.assert_not_awaited()
    submitted = await authenticated_client.get(url + "&submitted=true")
    assert submitted.status_code == 200
    assert 'data-series-source="gcd_local"' in submitted.text
    query = quick.await_args.args[0]
    assert set(query.sources) == {Source.GCD_LOCAL, Source.COMICVINE_LOCAL}
    assert query.limit_per_source == 20 and query.search_mode == "preview"
    full.assert_not_awaited()


@pytest.mark.parametrize("mode", ["preview", "full"])
@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (SourceStatus.TIMEOUT, "request timed out; try again in 37 seconds"),
        (SourceStatus.UNCONFIGURED, "needs credentials in Metadata settings"),
    ],
)
async def test_failed_search_is_not_presented_as_an_empty_catalog(
    authenticated_client, discovery, mode, status, reason
):
    full, quick = discovery
    search = quick if mode == "preview" else full
    search.return_value = SeriesDiscoveryRead(
        results=[],
        sources=[
            SourceOutcome(
                source=Source.METRON_API,
                status=status,
                retry_after_seconds=37 if status is SourceStatus.TIMEOUT else None,
            )
        ],
    )
    response = await authenticated_client.get(
        f"/series/add?q=Example&source=metron_api&search_mode={mode}"
    )
    assert response.status_code == 200
    assert reason in response.text
    assert "No metadata source completed this search" in response.text
    assert "No matches returned" not in response.text
    assert "No quick matches were found" not in response.text
    assert 'data-testid="add-series-full-search-button"' not in response.text


async def test_completed_empty_search_with_an_optional_disabled_source_still_offers_title_help(
    authenticated_client, discovery
):
    discovery[0].return_value = SeriesDiscoveryRead(
        results=[],
        sources=[
            SourceOutcome(source=Source.METRON_API, status=SourceStatus.EMPTY),
            SourceOutcome(source=Source.COMICVINE_API, status=SourceStatus.DISABLED),
        ],
    )
    response = await authenticated_client.get("/series/add?q=Example")
    assert "No matches returned" in response.text
    assert "Try the exact title" in response.text
    assert "No metadata source completed" not in response.text
    assert "ComicVine API: disabled" not in response.text


async def test_all_sources_disabled_points_to_settings_not_an_outage(
    authenticated_client, discovery
):
    discovery[0].return_value = SeriesDiscoveryRead(
        results=[], sources=[SourceOutcome(source=Source.METRON_API, status=SourceStatus.DISABLED)]
    )
    response = await authenticated_client.get("/series/add?q=Example")
    assert "No search sources are enabled. Enable a source in Metadata settings." in response.text
    assert "No metadata source completed" not in response.text
    assert "No matches returned" not in response.text


async def test_short_query_does_not_claim_a_completed_search(authenticated_client, discovery):
    response = await authenticated_client.get("/series/add?q=x")
    assert "No matches returned" not in response.text
    assert "Type a series name" in response.text
    discovery[0].assert_not_awaited()


@pytest.mark.parametrize("mode", ["preview", "full"])
@pytest.mark.parametrize("status", [SourceStatus.TIMEOUT, SourceStatus.RATE_LIMITED])
async def test_empty_and_failed_sources_do_not_claim_a_complete_search(
    authenticated_client, discovery, mode, status
):
    full, quick = discovery
    (quick if mode == "preview" else full).return_value = SeriesDiscoveryRead(
        results=[],
        sources=[
            SourceOutcome(source=Source.GCD_LOCAL, status=SourceStatus.EMPTY),
            SourceOutcome(source=Source.METRON_API, status=status, retry_after_seconds=37),
        ],
    )
    response = await authenticated_client.get(f"/series/add?q=Example&search_mode={mode}")
    assert "No matches from the sources that responded." in response.text
    assert "try again in 37 seconds" in response.text
    assert "No matches returned" not in response.text
    assert "Try the exact title" not in response.text
    if mode == "preview":
        assert 'data-testid="add-series-full-search-button"' in response.text
        assert "No quick matches were found" not in response.text


async def test_filter_preview_and_pagination_keep_source_and_do_not_repeat_search(
    authenticated_client, discovery
):
    discovery[0].return_value = SeriesDiscoveryRead(
        results=[candidate(Source.METRON_API, n, f"Series {n:02}") for n in range(1, 46)],
        sources=[SourceOutcome(source=Source.METRON_API, status=SourceStatus.OK)],
    )
    first = await authenticated_client.get("/series/add?q=Example&source=metron_api&sort=title")
    assert "Series 01" in first.text and "Series 21" not in first.text
    second = await authenticated_client.get(
        "/series/add?q=Example&source=metron_api&sort=title&page=2",
        headers={"HX-Request": "true"},
    )
    assert "Series 21" in second.text and "Series 01" not in second.text
    assert "source=metron_api" in second.text
    assert discovery[0].await_count == 1
    assert discovery[0].await_args.args[0].sources == [Source.METRON_API]
    await authenticated_client.get("/series/add?q=Example&source=metron_api&sort=-issue_count")
    assert discovery[0].await_count == 1
    await authenticated_client.get("/series/add?q=Example&source=metron_api&search_mode=preview")
    query = discovery[1].await_args.args[0]
    assert query.sources == [Source.METRON_API] and query.limit_per_source == 20
    assert query.search_mode == "preview"


async def test_expired_year_filter_does_not_send_a_fresh_search(authenticated_client, discovery):
    response = await authenticated_client.get(
        "/series/add?q=Expired&source=metron_api&result_year=2024",
        headers={"HX-Request": "true", "X-Pullbox-Filter-Results": "1"},
    )
    assert "These results have expired" in response.text
    discovery[0].assert_not_awaited()


async def test_title_sort_and_year_filter_use_all_loaded_series(authenticated_client, discovery):
    rows = [
        candidate(Source.METRON_API, n, title).model_copy(update={"year_start": year})
        for n, (title, year) in enumerate(
            [
                ("Punisher", 2001),
                ("The Punisher", 1986),
                ("A Punisher", None),
                ("Punisher Vol. 10", 2001),
                ("An Origin", 1986),
                ("The Punisher Vol. 2", 2001),
                *((f"X-Men {n}", 2024) for n in range(21)),
            ],
            1,
        )
    ]
    discovery[0].return_value = SeriesDiscoveryRead(
        results=rows, sources=[SourceOutcome(source=Source.METRON_API, status=SourceStatus.OK)]
    )
    url = "/series/add?q=Example&source=metron_api&sort=title"
    html = (await authenticated_client.get(url)).text
    assert html.count('data-testid="add-series-result-card"') == 20
    assert 'data-testid="result-year-filter"' in html
    positions = [html.index(f'data-series-external-id="{n}"') for n in (5, 2, 1, 3, 6, 4)]
    assert positions == sorted(positions)
    headers = {"HX-Request": "true", "X-Pullbox-Filter-Results": "1"}
    year = (await authenticated_client.get(url + "&result_year=2024", headers=headers)).text
    assert 'data-series-external-id="2"' not in year
    assert "result_year=2024&amp;page=2" in year
    page = (await authenticated_client.get(url + "&result_year=2024&page=2")).text
    assert page.count('data-testid="add-series-result-card"') == 1
    unknown = (await authenticated_client.get(url + "&result_year=unknown", headers=headers)).text
    assert unknown.count('data-testid="add-series-result-card"') == 1
    assert 'data-series-external-id="3"' in unknown
    assert discovery[0].await_count == 1


async def test_arc_year_filter_and_title_order_precede_paging(authenticated_client, monkeypatch):
    source = Source.METRON_API
    rows = [
        ProviderStoryArcRead(
            source=source,
            identity_namespace=source.identity_namespace,
            external_id=str(n),
            title=f"The Arc {n}" if n == 2 else f"Arc {n}",
            year_first_published=2020 if n < 22 else 2021,
        )
        for n in range(22, 0, -1)
    ]
    search = AsyncMock(
        return_value=StoryArcDiscoveryRead(
            results=rows, sources=[StoryArcSourceOutcome(source=source, status=SourceStatus.OK)]
        )
    )
    monkeypatch.setattr("pullbox.ui.metadata_arc_search.collect_arc_candidates", search)
    url = "/story-arcs/add?q=Arc&source=metron_api&sort=title"
    html = (await authenticated_client.get(url)).text
    assert html.count('data-testid="story-arc-result-card"') == 20
    assert html.index("The Arc 2") < html.index("Arc 10")
    assert 'data-testid="result-year-filter"' in html
    filtered = (await authenticated_client.get(url + "&result_year=2021")).text
    assert filtered.count('data-testid="story-arc-result-card"') == 1
    assert "Arc 22" in filtered
    assert search.await_count == 1


async def test_native_namespaces_do_not_collide_or_round_large_ids(authenticated_client, discovery):
    large_id = "123456789012345678901234567890"
    discovery[0].return_value.results = [
        candidate(Source.COMICVINE_API, 42, "CV match"),
        candidate(Source.METRON_API, 42, "Metron match"),
        candidate(Source.METRON_API, large_id, "Large identity"),
    ]
    response = await authenticated_client.get("/series/add?q=Example&source=metron_api")
    assert 'id="metadata-result-comicvine-42"' in response.text
    assert 'id="metadata-result-metron-42"' in response.text
    assert f'data-series-external-id="{large_id}"' in response.text
    assert f"selectResult({large_id}," not in response.text


async def test_unknown_source_is_rejected_before_provider_calls(authenticated_client, discovery):
    response = await authenticated_client.get("/series/add?q=Example&source=not-a-provider")
    assert response.status_code == 422
    discovery[0].assert_not_awaited()


async def test_cached_candidates_use_fresh_exact_owner_and_never_fuzzy_titles(
    authenticated_client, sec_db, discovery
):
    from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace
    from pullbox.core.metadata_identity_state import IdentityVerificationState
    from pullbox.models.metadata_identity import SeriesExternalIdentity
    from pullbox.models.series import Series

    url = "/series/add?q=Example&source=metron_api"
    first = await authenticated_client.get(url)
    assert 'data-series-external-id="42"' in first.text
    async with sec_db() as session:
        series = Series(title="Metron match", sort_title="Metron match", comicvine_id=42)
        session.add(series)
        await session.commit()
        series_id = series.id
    same_title_and_number = await authenticated_client.get(url)
    assert 'data-add-series-trigger="true"' in same_title_and_number.text
    async with sec_db() as session:
        session.add(
            SeriesExternalIdentity(
                series_id=series_id,
                identity_namespace=IdentityNamespace.METRON,
                external_id="42",
                verification_state=IdentityVerificationState.VERIFIED,
                evidence_kind=IdentityEvidenceKind.USER_SELECTION,
            )
        )
        await session.commit()
    owned = await authenticated_client.get(url)
    assert 'data-add-series-trigger="true"' not in owned.text
    assert f'href="/series/{series_id}"' in owned.text
    assert 'data-testid="add-series-existing-title-link"' in owned.text
    assert discovery[0].await_count == 1


@pytest.mark.parametrize("state", ["stale", "conflicted"])
async def test_unverified_claim_does_not_become_owned_through_legacy_bridge(
    authenticated_client, sec_db, discovery, state
):
    from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace
    from pullbox.core.metadata_identity_state import IdentityVerificationState
    from pullbox.models.metadata_identity import SeriesExternalIdentity
    from pullbox.models.series import Series

    discovery[0].return_value.results = [candidate(Source.COMICVINE_API, 42, "CV match")]
    async with sec_db() as session:
        series = Series(title="Existing", sort_title="Existing", comicvine_id=42)
        session.add(series)
        await session.flush()
        session.add(
            SeriesExternalIdentity(
                series_id=series.id,
                identity_namespace=IdentityNamespace.COMICVINE,
                external_id="42",
                verification_state=IdentityVerificationState(state),
                evidence_kind=IdentityEvidenceKind.USER_SELECTION,
            )
        )
        await session.commit()
    response = await authenticated_client.get("/series/add?q=Example&source=comicvine_api")
    assert "Identity needs review" in response.text
    assert 'data-add-series-trigger="true"' not in response.text
    assert 'data-testid="add-series-existing-title-link"' not in response.text


async def test_search_result_urls_cannot_be_active_content(authenticated_client, discovery):
    row = discovery[0].return_value.results[0]
    row.resource_url = "javascript:alert(42)"
    row.image_url = "https://private.example/secret.png"
    response = await authenticated_client.get("/series/add?q=Example&source=metron_api")
    assert "Metron match" in response.text
    assert "javascript:alert" not in response.text
    assert "private.example" not in response.text


async def test_proxy_search_uses_only_local_cover_tickets(
    authenticated_client, discovery, monkeypatch
):
    from pullbox.core import metadata_proxy

    route = metadata_proxy.ProxySettings(enabled=True, host="proxy.test", metron=True)
    monkeypatch.setattr(metadata_proxy, "_active", route)
    row = discovery[0].return_value.results[0]
    url = "https://static.metron.cloud/media/series/example.jpg"
    row.image_url = url
    response = await authenticated_client.get("/series/add?q=Proxied&source=metron_api")
    assert response.status_code == 200
    assert 'src="/api/v1/metadata/artwork/' in response.text
    assert 'data-series-cover-url="/api/v1/metadata/artwork/' in response.text
    assert url not in response.text
    assert row.image_url == url
