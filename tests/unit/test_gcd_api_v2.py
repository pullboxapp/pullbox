"""Offline fixtures use GCD beta v2 wire fields observed on 2026-10-06."""

from datetime import date

import httpx
import pytest
from pydantic import SecretStr

from pullbox.core.metadata_identity import MetadataSource
from pullbox.core.provider_cooldown import ProviderCooldown
from pullbox.providers.metadata.gcd_api_v2 import GcdApiV2Source
from pullbox.providers.metadata.sources import metadata_sources
from pullbox.schemas.metadata_sources import SeriesDiscoveryQuery, SourceCapability, SourceStatus
from pullbox.services.metadata_discovery import (
    MetadataSourceError,
    MetadataSourceRegistry,
    describe_source_policies,
)
from pullbox.services.metadata_sources import SourceRuntime, default_policy

TOKEN = "synthetic-gcd-token-not-a-credential"


async def test_server_retry_after_is_rounded_up_and_shared_without_repeating_request():
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(503, headers={"Retry-After": "1.5"})

    client = source(handle)
    try:
        with pytest.raises(MetadataSourceError) as raised:
            await client.series("50494")
        assert raised.value.status is SourceStatus.UNAVAILABLE
        assert raised.value.retry_after_seconds == 2
        with pytest.raises(MetadataSourceError) as held:
            await client.series("50494")
        assert held.value.status is SourceStatus.RATE_LIMITED
        assert len(calls) == 1
    finally:
        await client.close()


def series_row(identifier=50494):
    return {
        "id": identifier,
        "name": "Badrock",
        "sort_name": "Badrock",
        "year_began": 1995,
        "year_ended": 1996,
        "language": "en",
        "publisher": {"id": 709, "name": "Image"},
        "issue_count": 2,
        "notes": "",
        "modified": "2026-01-27T16:08:22Z",
        "active_issue_ids": [765609, 2038822, 1096257, 1096289, 765610],
    }


def issue_row(identifier=765609, number="1"):
    return {
        "id": identifier,
        "series": {"id": 50494, "name": "Badrock"},
        "number": number,
        "title": "",
        "variant_of": None,
        "key_date": "1995-03-00",
        "on_sale_date": "",
        "page_count": "36.000",
        "notes": "",
        "modified": "2026-01-27T16:08:21Z",
        "cover_url": "https://images.example.test/not-approved.jpg",
    }


@pytest.mark.parametrize("suffix", ["[Cover I - Invisible Variant]", "[Rose Besch]"])
def test_gcd_named_cover_and_legacy_number_keep_distinct_evidence(suffix):
    from pullbox.providers.metadata.gcd_api_normalization import issue_detail

    number = f"1A (688) {suffix}"
    detail = issue_detail(issue_row(number=number))
    assert detail.issue_number_text == "1A"
    assert detail.issue_number_key == "1A"
    assert detail.alternative_number_choice == "688"
    assert detail.gcd_number == number
    assert detail.edition_choices.label == suffix[1:-1]
    assert (
        issue_detail({**issue_row(number=number), "variant_name": "Official"}).edition_choices.label
        == "Official"
    )


@pytest.mark.parametrize(
    "number",
    [
        "[nn]",
        "1 [2nd Printing]",
        "4 (cover numbered #3 in error)",
        "1 (688) (689)",
        "2 (1) [The Fury Ashcan]",
        "1 [2022]",
        "1 (688) extra",
        "1 (Rose Besch Cover)",
    ],
)
def test_gcd_does_not_guess_base_numbers_from_uncertain_designations(number):
    from pullbox.providers.metadata.gcd_api_normalization import issue_detail

    row = issue_detail(issue_row(number=number))
    assert row.issue_number_text == number
    assert row.issue_number_key is None
    assert row.alternative_number_choice is None


def test_gcd_bracketed_artist_needs_review_and_keeps_its_variant_identity():
    from pullbox.providers.metadata.gcd_api_normalization import issue, issue_detail
    from pullbox.providers.metadata.gcd_api_v2 import GcdVariant

    row = issue_row(number="1 [Rose Besch]")
    assert issue(row).issue_number_text == "1 [Rose Besch]"
    assert issue(row).issue_number_key == "1"
    assert issue_detail(row).issue_number_text == "1"
    cover = GcdVariant.parse_row({**row, "variant_of": 700001})
    assert (cover.name, cover.base_id) == ("Rose Besch", "700001")


@pytest.mark.parametrize("number", ["1 (688)", "1 (688) [Rose Besch]"])
def test_gcd_api_referenced_variant_cannot_become_the_base_via_number_or_cache(number):
    from pullbox.providers.metadata.gcd_api_normalization import issue_detail
    from pullbox.schemas.metadata_sources import MetadataFetch, ProviderIssueRead
    from pullbox.services.metadata_read_cache import _from_cache

    detail = issue_detail({**issue_row(number=number), "variant_of": 700001})
    cached = _from_cache(
        MetadataFetch[ProviderIssueRead],
        {
            "status": "ok",
            "data": detail.model_dump(mode="json"),
        },
    ).data
    for item in (detail, cached):
        assert item.issue_number_text == number
        assert item.issue_number_key is None
        assert item.edition_choices is None


def test_preexisting_gcd_cache_keeps_the_wire_number_without_refetching():
    from pullbox.providers.metadata.gcd_api_normalization import issue
    from pullbox.schemas.metadata_sources import MetadataFetch, MetadataPage, ProviderIssueRead
    from pullbox.services.metadata_read_cache import _from_cache

    old = issue(issue_row()).model_dump(mode="json")
    old.update(issue_number_text="1 (688)", issue_number_key=None)
    # Old API details did not persist whether GCD named another record as the base.
    with pytest.raises(ValueError, match="variant"):
        _from_cache(MetadataFetch[ProviderIssueRead], {"status": "ok", "data": old})
    listing = _from_cache(
        MetadataFetch[MetadataPage[ProviderIssueRead]],
        {
            "status": "ok",
            "data": {"total": 1, "results": [old]},
        },
    ).data.results[0]
    local = {**old, "source": "gcd_local"}
    detail = _from_cache(MetadataFetch[ProviderIssueRead], {"status": "ok", "data": local}).data
    for result in (detail, listing):
        assert result.issue_number_text == "1"
        assert result.gcd_number == "1 (688)"
        assert result.alternative_number_choice == "688"


def source(handler):
    return GcdApiV2Source(
        SecretStr(TOKEN), transport=httpx.MockTransport(handler), cooldown=ProviderCooldown()
    )


async def test_library_cover_requires_the_exact_nonvariant_issue_and_parent():
    url = "https://files1.comics.org/img/gcd/covers_by_id/100/w400/100001.jpg?verify=123-a%2Fb%3D"
    row = {**issue_row(), "cover_url": url}
    client = source(lambda request: httpx.Response(200, json=row))
    try:
        result = await client.issue_cover("50494", "765609")
        assert result.data.get_secret_value() == url
        assert url not in repr(result)
        assert (await client.issue_cover("50495", "765609")).data is None
        assert (await client.issue_cover("50494", "765610")).data is None
        row["variant_of"] = 765608
        assert (await client.issue_cover("50494", "765609")).data is None
    finally:
        await client.close()


async def test_exact_series_normalizes_real_shape_without_cover_or_crosswalk_claims():
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json=series_row())

    client = source(handle)
    try:
        result = await client.series("0050494")
        assert result.status is SourceStatus.OK
        row = result.data
        assert row.external_id == "50494" and row.source is MetadataSource.GCD_API_V2
        assert row.identity_namespace.value == "gcd"
        assert row.title == "Badrock" and row.year_start == 1995
        assert row.publisher == "Image" and row.issue_count == 2
        assert row.resource_url == "https://www.comics.org/series/50494/"
        assert row.image_url is None and row.cross_identities == []
        assert requests[0].url == "https://www.comics.org/api/v2/series/50494/"
        assert requests[0].headers["authorization"] == f"Token {TOKEN}"
        assert "Pullbox/" in requests[0].headers["user-agent"]
    finally:
        await client.close()
    assert client.client.is_closed


@pytest.mark.parametrize("number,key", [("13a", "13A"), ("50-x", "50-X"), ("-1", "-1")])
async def test_exact_issue_preserves_lettered_numbers_and_does_not_invent_partial_dates(
    number, key
):
    client = source(lambda _: httpx.Response(200, json=issue_row(number=number)))
    try:
        result = await client.issue("765609")
        assert result.status is SourceStatus.OK
        assert result.data.issue_number_text == number and result.data.issue_number_key == key
        assert result.data.series_external_id == "50494"
        assert result.data.cover_date is None and result.data.store_date is None
        assert result.data.page_count == 36 and result.data.image_url is None
        assert result.data.cross_identities == []
    finally:
        await client.close()


@pytest.mark.parametrize(
    "rating,expected",
    [
        (" Parental Advisory ", "Parental Advisory"),
        ("", None),
        (None, None),
        (5, None),
        ({"name": "Teen"}, None),
        ("T\n+", None),
        ("X" * 129, None),
    ],
)
async def test_gcd_api_content_rating_keeps_only_bounded_printable_text(rating, expected):
    row = {**issue_row(), "rating": rating}
    client = source(lambda _: httpx.Response(200, json=row))
    try:
        result = await client.issue("765609")
        assert result.status is SourceStatus.OK
        assert result.data.page_count == 36
        assert result.data.content_rating == expected
    finally:
        await client.close()


@pytest.mark.parametrize(
    "extra,expected",
    [
        (
            {"barcode": "75960605963804111", "price": "2.99 USD", "variant_name": "Direct Edition"},
            {
                "prices": "2.99 USD",
                "upc": "75960605963804111",
                "gtin": "759606059638",
                "variant_name": "Direct Edition",
            },
        ),
        ({"variant_name": "Jahnoy Lindsay Cover"}, {"variant_name": "Jahnoy Lindsay Cover"}),
        ({"variant_name": "Unrelated", "variant_of": 12}, {}),
        ({"variant_name": "Unusable\nvalue"}, {}),
        ({"variant_name": "X" * 121}, {}),
        (
            {"price": "3.99 USD; 3.99 CAD", "isbn": "0-306-40615-2"},
            {"prices": "3.99 USD\n3.99 CAD", "isbn": "0-306-40615-2", "gtin": "9780306406157"},
        ),
        ({"barcode": "0036000291452"}, {"gtin": "0036000291452"}),
        (
            {
                "barcode": "036000291452",
                "no_barcode": True,
                "isbn": "0-306-40615-2",
                "no_isbn": True,
            },
            {},
        ),
        ({"barcode": "75960605963804112"}, {"upc": "75960605963804112", "gtin": "759606059638"}),
        ({"price": "2.99 USD; ?", "barcode": "75960605963904111", "isbn": "bad"}, {}),
        ({"price": "$2.99", "barcode": 759606059638, "isbn": False}, {}),
        ({"variant_of": 12, "barcode": "07480803238912", "price": "3.99 USD"}, {}),
    ],
)
async def test_gcd_api_edition_choices_are_exact_and_optional(extra, expected):
    from pullbox.services.issue_editor_sources import _values
    from pullbox.services.metadata_editions import EDITION_FIELDS

    client = source(lambda _: httpx.Response(200, json={**issue_row(), **extra}))
    try:
        result = await client.issue("765609")
        assert result.status is SourceStatus.OK
        values = _values(result.data)
        assert {k: v for k, v in values.items() if k in EDITION_FIELDS} == expected
    finally:
        await client.close()


@pytest.mark.parametrize(
    "label,key,expected",
    [
        ("December 2009", "2009-12-00", "December 2009"),
        ("Winter 2009", "2009-12-01", "Winter 2009"),
        ("", "2009-12-00", "2009-12"),
        (None, "2009-00-00", "2009"),
        ("", "0000-00-00", None),
        ("", "2009-13-00", None),
        ("", "2009-02-30", None),
        ("", "2009-12-01", None),
        ("X" * 256, "2009-12-01", None),
        ("December\n2009", "2009-12-00", None),
    ],
)
async def test_gcd_publication_date_choice_is_not_a_manufactured_day(label, key, expected):
    from pullbox.services.issue_editor_sources import _values

    row = {**issue_row(), "publication_date": label, "key_date": key}
    client = source(lambda _: httpx.Response(200, json=row))
    try:
        result = await client.issue("765609")
        assert result.status is SourceStatus.OK
        assert _values(result.data).get("publication_date") == expected
    finally:
        await client.close()


@pytest.mark.parametrize(
    "sale,uncertain,prefix,unverified",
    [
        ("1995", False, "1995", False),
        ("1995-02", False, "1995-02", False),
        ("1995-02-00", False, "1995-02", False),
        ("1995-00-00", False, "1995", False),
        ("", False, None, False),
        ("1995-02-15", True, None, True),
        ("1995-00-15", False, None, True),
    ],
)
def test_partial_store_date_survives_catalog_cache_without_inventing_a_day(
    sale, uncertain, prefix, unverified
):
    import json

    from pullbox.providers.metadata.gcd_api_normalization import issue
    from pullbox.schemas.metadata_sources import MetadataFetch, MetadataPage, ProviderIssueRead
    from pullbox.services.metadata_read_cache import _cache_payload, _from_cache

    row = issue(
        {**issue_row(number="[nn]"), "on_sale_date": sale, "on_sale_date_uncertain": uncertain}
    )
    model = MetadataFetch[MetadataPage[ProviderIssueRead]]
    payload = _cache_payload(
        model(status=SourceStatus.OK, data=MetadataPage(results=[row], total=1))
    )
    cached = _from_cache(model, json.loads(payload)).data.results[0]
    assert cached.store_date is None
    assert cached.gcd_store_date_partial == prefix
    assert cached.gcd_store_date_unverified is unverified


@pytest.mark.parametrize("label,expected", [("March 1995", None), ("1995-03-01", "1995-03-01")])
def test_gcd_api_catalog_and_detail_share_cover_date_precision(label, expected):
    from pullbox.providers.metadata.gcd_api_normalization import issue, issue_detail
    from pullbox.services.issue_editor_sources import _values

    raw = {**issue_row(), "key_date": "1995-03-01", "publication_date": label}
    for row in (issue(raw), issue_detail(raw)):
        assert row.publication_date_choice == label
        assert _values(row).get("cover_date") == expected


async def test_full_dates_are_distinct_and_fractional_page_counts_stay_unknown():
    row = {
        **issue_row(),
        "key_date": "1995-03-01",
        "on_sale_date": "1995-02-15",
        "page_count": "36.5",
    }
    client = source(lambda _: httpx.Response(200, json=row))
    try:
        result = await client.issue("765609")
        assert result.data.cover_date == date(1995, 3, 1)
        assert result.data.store_date == date(1995, 2, 15)
        assert result.data.page_count is None
    finally:
        await client.close()


async def test_issue_catalog_uses_proven_base_variant_filter_and_exact_parent():
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(
            200, json={"count": 2, "next": None, "results": [issue_row(), issue_row(765610, "2")]}
        )

    client = source(handle)
    try:
        result = await client.issues("50494")
        assert result.status is SourceStatus.OK
        assert result.data.total == 2 and result.data.next_page is None
        assert [row.external_id for row in result.data.results] == ["765609", "765610"]
        assert dict(requests[0].url.params) == {
            "series": "50494",
            "variant_of": "false",
            "page_size": "100",
            "page": "1",
        }
    finally:
        await client.close()


@pytest.mark.parametrize("bad", [True, 0, -1, "../1", 1.5])
async def test_wrong_or_invalid_detail_identity_is_rejected(bad):
    client = source(lambda _: httpx.Response(200, json=series_row(bad)))
    try:
        with pytest.raises(MetadataSourceError) as raised:
            await client.series("50494")
        assert raised.value.status is SourceStatus.INCOMPATIBLE_RESPONSE
    finally:
        await client.close()


@pytest.mark.parametrize(
    "code,status",
    [
        (401, SourceStatus.AUTHENTICATION_FAILED),
        (403, SourceStatus.AUTHENTICATION_FAILED),
        (429, SourceStatus.RATE_LIMITED),
        (503, SourceStatus.UNAVAILABLE),
    ],
)
async def test_provider_failure_is_typed_and_never_contains_token_or_response_body(code, status):
    client = source(lambda _: httpx.Response(code, text=TOKEN, headers={"Retry-After": "30"}))
    try:
        with pytest.raises(MetadataSourceError) as raised:
            await client.series("50494")
        assert raised.value.status is status and TOKEN not in str(raised.value)
    finally:
        await client.close()


async def test_redirect_does_not_forward_credentials_or_follow_foreign_origin():
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(302, headers={"Location": "https://foreign.example.test/"})

    client = source(handle)
    try:
        with pytest.raises(MetadataSourceError) as raised:
            await client.series("50494")
        assert raised.value.status is SourceStatus.INCOMPATIBLE_RESPONSE
        assert len(calls) == 1 and calls[0].url.host == "www.comics.org"
    finally:
        await client.close()


async def test_search_caps_broad_candidates_and_reuses_one_page_per_collection():
    requests = []
    rows = [{**series_row(i), "name": f"Badrock candidate {i}"} for i in range(1, 101)]

    def handle(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "count": 3756,
                "next": "https://www.comics.org/api/v2/series/?name=Badrock&page_size=100&page=2&year_began=1995",
                "results": rows,
            },
        )

    client = source(handle)
    try:
        first = await client.search(
            SeriesDiscoveryQuery(query="Badrock", year=1995, limit_per_source=20), 0
        )
        last = await client.search(
            SeriesDiscoveryQuery(query="Badrock", year=1995, limit_per_source=20), 80
        )
        assert len(first.results) == 20 and first.next_offset == 20
        assert [row.external_id for row in last.results] == [str(i) for i in range(81, 101)]
        assert last.total == 3756 and last.next_offset is None and last.truncated
        assert len(requests) == 1
        assert dict(requests[0].url.params) == {
            "name": "Badrock",
            "year_began": "1995",
            "page_size": "100",
            "page": "1",
        }
    finally:
        await client.close()


async def test_beta_continuation_is_not_a_production_connection_check():
    client = source(
        lambda _: httpx.Response(
            200,
            json={
                "count": 2,
                "next": "https://beta.comics.org/api/v2/series/?page_size=1&page=2",
                "results": [series_row()],
            },
        )
    )
    try:
        with pytest.raises(MetadataSourceError) as raised:
            await client.check()
        assert raised.value.status is SourceStatus.INCOMPATIBLE_RESPONSE
    finally:
        await client.close()


def test_registry_advertises_only_implemented_gcd_capabilities():
    registration = metadata_sources().get(MetadataSource.GCD_API_V2)
    assert registration is not None
    assert registration.capabilities == frozenset(
        {
            SourceCapability.SERIES_SEARCH,
            SourceCapability.SERIES_DETAILS,
            SourceCapability.ISSUE_LIST,
            SourceCapability.ISSUE_DETAILS,
            SourceCapability.STORY_ARC_SEARCH,
            SourceCapability.STORY_ARC_DETAILS,
            SourceCapability.STORY_ARC_ISSUES,
        }
    )
    descriptor = describe_source_policies(
        [default_policy(MetadataSource.GCD_API_V2).model_copy(update={"enabled": True})],
        gcd_api_enabled=True,
    )[0]
    assert descriptor.availability is SourceStatus.UNCONFIGURED


@pytest.mark.parametrize("operation", ["series", "story_arc", "story_arc_issues"])
async def test_disabled_feature_never_constructs_or_calls_gcd_transport(monkeypatch, operation):
    def unexpected(*args, **kwargs):
        pytest.fail("Disabled GCD feature executed a provider factory")

    monkeypatch.setattr("pullbox.providers.metadata.gcd_api_v2.GcdApiV2Source.__init__", unexpected)
    policy = default_policy(MetadataSource.GCD_API_V2).model_copy(
        update={"enabled": True, "credential_configured": True}
    )
    registry = MetadataSourceRegistry(
        [SourceRuntime(policy, SecretStr(TOKEN))], gcd_api_enabled=False
    )
    result = await getattr(registry, operation)(MetadataSource.GCD_API_V2, "50494")
    assert result.status is SourceStatus.FEATURE_DISABLED


@pytest.mark.parametrize(
    "updates",
    [
        {"count": None},
        {"count": True},
        {"count": 3},
        {"next": "https://foreign.example.test/issues/?page=2"},
        {"results": [issue_row(), issue_row()]},
        {"results": [issue_row(), {**issue_row(765610, "2"), "series": {"id": 9}}]},
        {"results": [issue_row(), {**issue_row(765610, "2"), "variant_of": 765609}]},
    ],
)
async def test_incomplete_duplicate_foreign_or_variant_catalog_cannot_claim_completion(updates):
    payload = {
        "count": 2,
        "next": None,
        "results": [issue_row(), issue_row(765610, "2")],
        **updates,
    }
    client = source(lambda _: httpx.Response(200, json=payload))
    try:
        with pytest.raises(MetadataSourceError) as raised:
            await client.issues("50494")
        assert raised.value.status is SourceStatus.INCOMPATIBLE_RESPONSE
    finally:
        await client.close()


@pytest.mark.parametrize(
    "body,content_type",
    [
        (b'{"id":50494,"id":765609}', "application/json"),
        (b'{"id":NaN}', "application/json"),
        (b"x" * (2 * 1024 * 1024 + 1), "application/json"),
        (b"<html>challenge</html>", "text/html"),
    ],
    ids=["duplicate-id", "non-finite-id", "oversized-body", "html-challenge"],
)
async def test_malformed_or_oversized_provider_body_is_a_safe_failure(body, content_type):
    client = source(
        lambda _: httpx.Response(200, content=body, headers={"Content-Type": content_type})
    )
    try:
        with pytest.raises(MetadataSourceError) as raised:
            await client.series("50494")
        assert raised.value.status is SourceStatus.INCOMPATIBLE_RESPONSE
    finally:
        await client.close()


async def test_rate_limit_is_shared_without_an_automatic_retry():
    calls = []
    cooldown = ProviderCooldown()

    def handle(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "60"})

    for _ in range(2):
        client = GcdApiV2Source(
            SecretStr(TOKEN), transport=httpx.MockTransport(handle), cooldown=cooldown
        )
        try:
            with pytest.raises(MetadataSourceError) as raised:
                await client.issue("765609")
            assert raised.value.status is SourceStatus.RATE_LIMITED
            assert raised.value.retry_after_seconds > 0
        finally:
            await client.close()
    assert len(calls) == 1


async def test_timeout_is_not_reported_as_an_empty_catalog():
    def handle(request):
        raise httpx.ReadTimeout("synthetic timeout")

    client = source(handle)
    try:
        with pytest.raises(MetadataSourceError) as raised:
            await client.issues("50494")
        assert raised.value.status is SourceStatus.TIMEOUT
    finally:
        await client.close()
