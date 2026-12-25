"""Restart and request-budget checks. Never contact the provider."""

import asyncio
import os
import sys
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, call

import pytest
from sqlalchemy import select

from pullbox.core.metadata_scheduling import background_sync
from pullbox.models.metadata_identity import IssueExternalIdentity, IssueProviderObservation
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.models.whats_new import WhatsNewCacheKind, WhatsNewReleaseCache
from pullbox.providers.metadata.locg import (
    CatalogPreviewError,
    LocgDeniedError,
    LocgDiscovery,
    LocgPausedError,
    Publication,
    PublicationPage,
    SeriesHit,
    SeriesPage,
)
from pullbox.providers.metadata.locg_reader import LocgPreviewReader
from tests.api.test_locg_editor import linked as linked
from tests.api.test_metadata_sources_api import csrf
from tests.unit.test_locg_reader import proxy as proxy
from tests.unit.test_locg_reader import response, titles
from tests.unit.test_locg_reader import transport as transport

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
pytest_plugins = ["conftest_security"]


def storage(db, **kw):
    from pullbox.services.locg_cache import LocgStore

    return LocgStore(db, **kw)


async def compare(client, editor, **body):
    result = await client.post(editor + "/sources", json=body, headers=csrf(client))
    assert result.status_code == 200, result.text
    return result.json()["sources"][0]


async def test_catalog_then_direct_across_restarts(linked, authenticated_client, sec_db, sec_app):
    reader, editor = linked
    parent = SeriesHit(id=178012, title="Absolute Batman")

    def restart():
        service = LocgDiscovery(reader, store=storage(sec_db))
        sec_app.state.locg_discovery = service
        return service

    await restart().linked_catalog(parent, 1)
    await restart().linked_catalog(parent, 1)
    reader.catalog.assert_awaited_once()
    restart()
    assert (await compare(authenticated_client, editor))["values"]["page_count"] == "28"
    reader.catalog.assert_awaited_once()
    assert reader.issue_details.await_args.args[1].slug == "absolute-batman-18"
    restart()
    assert (await compare(authenticated_client, editor))["values"]["page_count"] == "28"
    reader.issue_details.assert_awaited_once()
    reader.issue_details.return_value = reader.issue_details.return_value.model_copy(
        update={"page_count": 30}
    )
    refreshed = await compare(authenticated_client, editor, locg_refresh=True)
    assert refreshed["values"]["page_count"] == "30"
    assert reader.issue_details.await_count == 2 and reader.catalog.await_count == 1
    restart()
    assert (await compare(authenticated_client, editor))["values"]["page_count"] == "30"


async def release(db, **changes):
    fields = dict(
        locg_series_id=178012,
        locg_issue_id=5543663,
        issue_number="18",
        series={"locg_series_id": 178012, "title": "Absolute Batman"},
        title="Absolute Batman #18 2nd Printing",
        locg_url="https://leagueofcomicgeeks.com/comic/1511525/absolute-batman-18?variant=5543663",
    )
    now = datetime.now(UTC)
    async with db.begin() as session:
        session.add(
            WhatsNewReleaseCache(
                cache_kind=WhatsNewCacheKind.CURRENT_WEEK,
                cache_key="one",
                payload={"issues": [{**fields, **changes}]},
                fetched_at=now,
                last_successful_refresh_at=now,
            )
        )


def exact_release(**changes):
    item = {
        "locg_series_id": 178012,
        "locg_issue_id": 1511525,
        "issue_number": "18",
        "series": {"locg_series_id": 178012, "title": "Absolute Batman"},
        "title": "Absolute Batman #18",
        "locg_url": "https://leagueofcomicgeeks.com/comic/1511525/absolute-batman-18",
        "store_date": "2026-03-11",
        "currency": "USD",
        "price": "4.99",
        "community_rating": 4.4,
        "community_counts": {"read": 17},
        "variant_count": 12,
    }
    return {**item, **changes}


async def insert_feed(db, *items, upcoming=False, age=timedelta()):
    stamp = datetime.now(UTC) - age
    group = {"issues": list(items)}
    async with db.begin() as session:
        session.add(
            WhatsNewReleaseCache(
                cache_key="upcoming:all" if upcoming else "week:one",
                cache_kind=WhatsNewCacheKind.UPCOMING
                if upcoming
                else WhatsNewCacheKind.CURRENT_WEEK,
                fetched_at=stamp,
                last_successful_refresh_at=stamp,
                payload={"weeks": [group]} if upcoming else group,
            )
        )


@pytest.mark.parametrize("upcoming", [False, True])
async def test_exact_release_supplies_choices_without_lookup(
    linked, sec_db, sec_app, authenticated_client, upcoming
):
    reader, editor = linked
    store = storage(sec_db)
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=store)
    await insert_feed(sec_db, exact_release(), upcoming=upcoming)
    client = authenticated_client
    original = (await client.get(editor + "/library")).json()
    opened = (await client.get(editor + "/sources")).json()["sources"][0]
    assert opened["values"] == {
        "store_date": "2026-03-11",
        "prices": "4.99 USD",
        "community_rating": "4.4",
    }
    assert opened["status"] == "ok" and opened["checked_at"]
    assert "What's New" in opened["notice"] and "Refresh LOCG" in opened["notice"]
    assert set(opened["proofs"]) == set(opened["field_labels"]) == set(opened["values"])
    assert set(opened["field_labels"].values()) == {"LOCG (What's New)"}
    assert (await compare(client, editor))["values"] == opened["values"]
    assert not reader.mock_calls
    assert (await store.diagnostics()).total == 0
    assert (await client.get(editor + "/library")).json() == original
    async with sec_db() as session:
        assert not await session.scalar(select(IssueProviderObservation))
    edits = {
        field: dict(
            source="custom",
            value=value,
            protect=False,
            selection=dict(source="locg", proof=opened["proofs"][field]),
        )
        for field, value in opened["values"].items()
    }
    saved = await client.patch(
        editor + "/library",
        json=dict(library_revision=original["revision"], edits=edits),
        headers=csrf(client),
    )
    assert saved.status_code == 200, saved.text
    for field, value in opened["values"].items():
        assert saved.json()["values"][field] == value
        assert saved.json()["source_labels"][field] == "LOCG"


async def test_release_refresh_is_explicit_and_does_not_replace_detail(
    linked, sec_db, sec_app, authenticated_client
):
    reader, editor = linked
    store = storage(sec_db)
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=store)
    await insert_feed(sec_db, exact_release(store_date="2026-03-01"))
    assert (await compare(authenticated_client, editor))["values"]["store_date"] == "2026-03-01"
    assert not reader.mock_calls
    fresh = await compare(authenticated_client, editor, locg_refresh=True)
    assert fresh["values"]["page_count"] == "28" and fresh["values"]["store_date"] == "2026-03-11"
    assert fresh["values"]["community_rating"] == "4.4"
    assert fresh["values"]["prices"] == "4.99 USD"
    assert "price_options" not in fresh
    assert "has no currency code" not in (fresh["notice"] or "")
    assert "store_date" not in fresh["field_labels"]
    reader.catalog.assert_not_awaited()
    reader.issue_details.assert_awaited_once()
    assert (await compare(authenticated_client, editor))["values"] == fresh["values"]
    reader.issue_details.assert_awaited_once()


@pytest.mark.parametrize("changes", [{"price": "2.99"}, {"currency": "EUR"}])
async def test_release_price_must_not_disagree_with_detail(
    linked, sec_db, sec_app, authenticated_client, changes
):
    reader, editor = linked
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=storage(sec_db))
    await insert_feed(sec_db, exact_release(**changes))
    full = await compare(authenticated_client, editor, locg_refresh=True)
    assert full["values"]["page_count"] == "28"
    assert "prices" not in full["values"] and "$4.99" in full["notice"]
    assert full["price_options"]["display"] == "$4.99"


async def test_variant_only_while_held_reports_denial_without_lookup(
    linked, sec_db, sec_app, authenticated_client
):
    reader, editor = linked
    store = storage(sec_db)
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=store)
    await release(
        sec_db, store_date="2026-09-02", currency="USD", price="4.99", community_rating=4.4
    )
    started = await store.reserve("Issue details")
    await store.finish(started, 403, hold=True, challenge_confirmed=True)
    before = await store.diagnostics()
    opened = (await authenticated_client.get(editor + "/sources")).json()["sources"][0]
    assert "403" in opened["notice"] and not opened["values"]
    assert await compare(authenticated_client, editor) == opened
    assert (await store.diagnostics()) == before
    assert not reader.mock_calls


async def test_release_values_survive_hold_without_resuming(
    linked, sec_db, sec_app, authenticated_client
):
    _, editor = linked
    store = storage(sec_db)
    start = await store.reserve("Issue details")
    await store.finish(start, 403, hold=True, challenge_confirmed=True)
    original = await store.diagnostics()
    await insert_feed(sec_db, exact_release())
    sec_app.state.locg_discovery = LocgDiscovery(LocgPreviewReader(store=store), store=store)
    for kwargs in ({}, {"locg_refresh": True}):
        row = await compare(authenticated_client, editor, **kwargs)
        assert row["values"]["prices"] == "4.99 USD"
        assert "What's New" in row["notice"] and "403" in row["notice"]
    state = await store.diagnostics()
    assert state.hold == original.hold and state.total == 1 and state.challenge_confirmed


@pytest.mark.parametrize(
    "changes",
    [
        {"locg_series_id": 77},
        {"series": {"locg_series_id": 77}},
        {"issue_number": "18A"},
        {"locg_issue_id": 5543663},
        {
            "locg_url": "https://leagueofcomicgeeks.com/comic/1511525/absolute-batman-18?variant=5543663",
            "locg_issue_id": 5543663,
        },
        {
            "locg_url": "https://leagueofcomicgeeks.com/comic/1511525/absolute-batman-18?variant=5543663"
        },
        {"locg_url": "https://elsewhere.test/comic/1511525/absolute-batman-18"},
        {"variant_of": 5543663},
    ],
)
async def test_release_not_the_linked_edition_is_never_offered(
    linked, sec_db, sec_app, authenticated_client, changes
):
    reader, editor = linked
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=storage(sec_db))
    await insert_feed(sec_db, exact_release(**changes))
    opened = (await authenticated_client.get(editor + "/sources")).json()["sources"][0]
    assert not opened["values"] and not opened.get("proofs")
    assert not reader.mock_calls


@pytest.mark.parametrize("age", [timedelta(hours=7), timedelta(hours=-1)])
async def test_release_freshness_is_not_the_detail_ttl(
    linked, sec_db, sec_app, authenticated_client, age
):
    reader, editor = linked
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=storage(sec_db))
    await insert_feed(sec_db, exact_release(), age=age)
    opened = (await authenticated_client.get(editor + "/sources")).json()["sources"][0]
    assert not opened["values"]
    assert (await compare(authenticated_client, editor))["values"]["page_count"] == "28"
    reader.issue_details.assert_awaited_once()


async def test_release_rejects_disagreements_and_unsafe_values(
    linked, sec_db, sec_app, authenticated_client
):
    reader, editor = linked
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=storage(sec_db))
    await insert_feed(sec_db, exact_release(community_rating=6, currency=None))
    single = (await authenticated_client.get(editor + "/sources")).json()["sources"][0]
    assert single["values"] == {"store_date": "2026-03-11"}
    await insert_feed(sec_db, exact_release(store_date="2026-03-02"), upcoming=True)
    both = (await authenticated_client.get(editor + "/sources")).json()["sources"][0]
    assert not both["values"]
    assert not reader.mock_calls


async def test_variant_can_only_supply_validated_base_address(
    linked, authenticated_client, sec_db, sec_app
):
    await release(sec_db)
    reader, editor = linked
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=storage(sec_db))
    row = await compare(authenticated_client, editor)
    reader.catalog.assert_not_awaited()
    parent, hit = reader.issue_details.await_args.args
    assert (parent, hit.id, hit.slug, hit.title, hit.variant_of) == (
        178012,
        1511525,
        "absolute-batman-18",
        "Absolute Batman #18",
        None,
    )
    assert row["values"]["page_count"] == "28"
    assert "Printing" not in str(row)


@pytest.mark.parametrize(
    "changes",
    [
        {"locg_series_id": 123},
        {"locg_issue_id": 123},
        {"issue_number": "18A"},
        {"locg_url": "https://elsewhere.test/comic/1511525/book?variant=5543663"},
        {"locg_url": "https://leagueofcomicgeeks.com/comic/1511525/book?variant=5543663&x=2"},
        {"locg_url": "https://leagueofcomicgeeks.com/comic/1511525/../?variant=5543663"},
        {"locg_url": "https://leagueofcomicgeeks.com/comic/1511525/"},
    ],
)
async def test_bad_hint_never_supplies_a_route(linked, sec_db, changes):
    await release(sec_db, **changes)
    assert (
        await storage(sec_db).locator(
            SeriesHit(id=178012, title="Absolute Batman"), "18", "1511525"
        )
        is None
    )


async def test_denial_protects_queued_and_future_readers(sec_db, transport):
    _, get = transport
    get.side_effect = response({}, 403)

    def reader():
        return LocgPreviewReader(store=storage(sec_db))

    shared = reader()
    results = await asyncio.gather(
        shared.series("Book"), shared.series("Another"), return_exceptions=True
    )
    assert all(isinstance(r, CatalogPreviewError) for r in results)
    with pytest.raises(CatalogPreviewError, match="403"):
        await reader().series("After restart")
    get.assert_awaited_once()
    status = await storage(sec_db).diagnostics()
    assert status.hold and status.used == 1 and status.last_status == 403
    assert "Book" not in str(status) and "proxy.test" not in str(status)


@pytest.mark.parametrize(
    "headers,confirmed,reason",
    [
        ({"Cf-MiTiGaTeD": " Challenge "}, True, "Cloudflare confirmed a browser challenge"),
        ({"cf-mitigated": "other"}, False, "No challenge was confirmed"),
        ({"Server": "cloudflare"}, False, "No challenge was confirmed"),
    ],
)
async def test_403_records_only_explicit_challenge_evidence(
    sec_db, transport, headers, confirmed, reason
):
    factory, get = transport
    get.side_effect = response(
        "challenge private-body", 403, {**headers, "Set-Cookie": "private-cookie"}
    )
    row = Publication(id=321, title="Book #1", slug="book-1")
    with pytest.raises(LocgDeniedError, match=reason) as denied:
        await LocgPreviewReader(store=storage(sec_db)).issue_details(42, row)
    state = await storage(sec_db).diagnostics()
    assert state.hold and state.last_status == 403 and state.challenge_confirmed is confirmed
    assert str(denied.value) == state.message
    with pytest.raises(LocgDeniedError, match=reason):
        await LocgPreviewReader(store=storage(sec_db)).series("After restart")
    factory.assert_called_once()
    get.assert_awaited_once()
    factory.return_value.close.assert_awaited_once()
    for sensitive in ("private-", "book-1", "cf-mitigated", "set-cookie", "proxy.test"):
        assert sensitive not in (state.model_dump_json() + state.message).lower()


def test_existing_403_has_no_challenge_evidence():
    from pullbox.services.locg_budget import Budget

    state = Budget.model_validate({"attempts": [], "last_status": 403, "hold": "a" * 32})
    assert state.challenge_confirmed is None
    assert "No challenge information was recorded" in state.message


async def test_disabling_only_locg_during_wait_never_sends_or_creates_a_hold(
    sec_db, transport, monkeypatch
):
    from pullbox.core import metadata_proxy

    now = datetime.now(UTC)
    store = storage(sec_db, now=lambda: now)
    reader = LocgPreviewReader(store=store)
    factory, get = transport
    get.side_effect = response(titles())
    await reader.series("First")

    async def disable_locg(seconds):
        nonlocal now
        now += timedelta(seconds=seconds)
        other = metadata_proxy.ProxySettings(enabled=True, host="proxy.test", metron=True)
        monkeypatch.setattr(metadata_proxy, "_active", other)

    monkeypatch.setattr(asyncio, "sleep", disable_locg)
    with pytest.raises(CatalogPreviewError, match="Metadata proxy"):
        await reader.series("Second")
    get.assert_awaited_once()
    factory.return_value.close.assert_awaited_once()
    usage = await store.diagnostics()
    assert not usage.hold and not usage.active_until
    assert usage.total == usage.used == 1
    assert usage.last_status == 200


async def test_queued_request_rechecks_proxy_after_reserving(sec_db, transport, monkeypatch, proxy):
    from pullbox.core import metadata_proxy

    now = datetime.now(UTC)
    store = storage(sec_db, now=lambda: now)
    reader = LocgPreviewReader(store=store)
    factory, get = transport
    get.side_effect = response(titles())
    await reader.series("First")
    first = factory.return_value
    second = AsyncMock()
    second.get.side_effect = response(titles())
    factory.return_value = second

    async def replace_proxy(seconds):
        nonlocal now
        now += timedelta(seconds=seconds)
        monkeypatch.setattr(metadata_proxy, "_active", proxy.model_copy(update={"port": 1090}))

    monkeypatch.setattr(asyncio, "sleep", replace_proxy)
    await reader.series("Second")
    first.close.assert_awaited_once()
    first.get.assert_awaited_once()
    second.get.assert_awaited_once()
    assert factory.call_args.kwargs["proxy"] == "socks5h://proxy.test:1090"
    assert (await store.diagnostics()).used == 2
    await reader.aclose()


@pytest.mark.parametrize("limit", ["rows", "bytes"])
async def test_oversize_series_search_is_not_cached_or_held_across_readers(
    sec_db, transport, monkeypatch, limit
):
    from tests.unit.test_locg_reader import large_search

    now = datetime.now(UTC)
    waits = []

    async def advance(seconds):
        nonlocal now
        waits.append(seconds)
        now += timedelta(seconds=seconds)

    monkeypatch.setattr(asyncio, "sleep", advance)
    _, get = transport
    store = storage(sec_db, now=lambda: now)

    def discovery():
        return LocgDiscovery(LocgPreviewReader(store=store), store=store)

    data = large_search(1001) if limit == "rows" else {**large_search(1), "extra": "x" * 2097152}
    get.side_effect = response(data)
    rejected = await discovery().search("Broad", series_only=True)
    assert not rejected.groups and ("1,000" if limit == "rows" else "2 MiB") in rejected.notice
    assert await store.search("Broad") is None
    state = await store.diagnostics()
    assert state.used == 1 and not state.hold and not state.paused_until and not state.active_until
    assert not state.last_success
    get.side_effect = response(large_search(1000))
    for _ in range(2):
        accepted = await discovery().search("Specific", series_only=True)
        assert len(accepted.groups) == 1000
    assert waits == [20] and get.await_count == 2
    assert (await store.diagnostics()).used == 2


async def test_oversize_detail_counts_once_without_stopping_the_next_issue(
    sec_db, transport, monkeypatch
):
    from types import SimpleNamespace

    from tests.unit.test_locg_reader import detail_html

    now = datetime.now(UTC)
    waits = []

    async def advance(seconds):
        nonlocal now
        waits.append(seconds)
        now += timedelta(seconds=seconds)

    monkeypatch.setattr(asyncio, "sleep", advance)
    _, get = transport
    store = storage(sec_db, now=lambda: now)
    reader = LocgPreviewReader(store=store)
    body = detail_html().encode().ljust(5 * 1024 * 1024)

    async def send(url, content_callback, **kwargs):
        content_callback(body)
        if url.endswith("/too-large"):
            content_callback(b"x")
        return SimpleNamespace(status_code=200)

    get.side_effect = send
    oversized = Publication(id=322, title="Too large", slug="too-large")
    with pytest.raises(CatalogPreviewError, match="5 MiB"):
        await reader.issue_details(42, oversized)
    state = await store.diagnostics()
    assert state.used == 1 and not state.hold and not state.paused_until and not state.active_until
    assert not state.last_success
    get.assert_awaited_once()

    result = await reader.issue_details(42, Publication(id=321, title="Book #1", slug="book-1"))
    assert result and result.page_count == 28
    assert waits == [30] and get.await_count == 2
    state = await store.diagnostics()
    assert state.used == 2 and state.last_status == 200 and not state.hold


async def test_restart_preserves_limit_and_spacing(sec_db, transport, monkeypatch):
    now = datetime.now(UTC)
    intervals = [10, 17, 20] * 41
    draw = Mock(side_effect=[n for search in intervals for n in (30, search)])
    monkeypatch.setattr("pullbox.services.locg_budget.randint", draw)
    waits = []

    async def advance(seconds):
        nonlocal now
        waits.append(seconds)
        now += timedelta(seconds=seconds)

    monkeypatch.setattr(asyncio, "sleep", advance)
    _, get = transport
    get.side_effect = response(titles())

    def reader():
        return LocgPreviewReader(store=storage(sec_db, now=lambda: now))

    start = now
    for _ in range(120):
        await reader().series("Book")
    assert waits == intervals[:119]
    assert now - start == timedelta(seconds=sum(intervals[:119]))
    with pytest.raises(LocgPausedError, match="hourly"):
        await reader().series("Book")
    assert get.await_count == 120
    assert draw.call_args_list == [call(15, 30), call(10, 20)] * 120
    now = start + timedelta(hours=1, seconds=1)
    await reader().series("Book")
    assert get.await_count == 121


async def test_reserved_slots_follow_combined_rolling_usage_across_restarts(sec_db, transport):
    start = now = datetime.now(UTC)
    store = storage(sec_db, now=lambda: now)
    with background_sync():
        for _ in range(100):
            started = await store.reserve("Issue details")
            await store.finish(started, 200)
            now += timedelta(seconds=30)
        with pytest.raises(LocgPausedError, match="hourly") as bg:
            await store.reserve("Search")
        assert bg.value.seconds == 600
    for _ in range(20):
        started = await store.reserve("Search")
        await store.finish(started, 200)
        now += timedelta(seconds=20)
    store = storage(sec_db, now=lambda: now)
    with pytest.raises(LocgPausedError, match="hourly") as interactive:
        await store.reserve("Issue details")
    assert interactive.value.seconds == 200
    with background_sync(), pytest.raises(LocgPausedError) as bg:
        await store.reserve("Catalog")
    # At 120 used, 21 timestamps have to expire for a background request to fit.
    assert bg.value.seconds == 800
    now = start + timedelta(seconds=4200)
    with background_sync():
        assert await store.reserve("Catalog") == now
    assert (await store.diagnostics()).used == 100


@pytest.mark.parametrize("operation", ["Search", "Editions", "Issue counts"])
async def test_incoming_operation_determines_spacing(sec_db, transport, monkeypatch, operation):
    now = datetime.now(UTC)
    store = storage(sec_db, now=lambda: now)
    delays = []

    async def advance(delay):
        nonlocal now
        delays.append(delay)
        now += timedelta(seconds=delay)

    monkeypatch.setattr(asyncio, "sleep", advance)
    for kind in ("Issue details", operation, "Catalog"):
        await store.finish(await store.reserve(kind), 200)
    with background_sync():
        await store.finish(await store.reserve("Search"), 200)
    assert delays == [20, 30, 30]


async def test_background_spacing_yields_to_interactive_search(sec_db, transport):
    from pullbox.services.locg_budget import DetailTiming, detail_timeout

    now = datetime.now(UTC)
    store = storage(sec_db, now=lambda: now)
    await store.finish(await store.reserve("Catalog"), 200)
    now += timedelta(seconds=21)
    reader = LocgPreviewReader(store=store)
    discovery = LocgDiscovery(reader, store=store)
    _, get = transport
    get.side_effect = response(titles())
    timing = DetailTiming()

    async def background():
        with background_sync():
            async with detail_timeout(1, timing):
                await discovery.editor_series("Background", "42", remote=True, revalidate=True)

    task = asyncio.create_task(background())
    try:
        async with asyncio.timeout(2):
            while not timing.spacing_until:
                await asyncio.sleep(0.005)
            assert (await discovery.search("Book", series_only=True)).groups
            with pytest.raises(LocgPausedError):
                await task
        get.assert_awaited_once()
        assert dict(get.await_args.kwargs["params"])["title"] == "Book"
        assert (await store.diagnostics()).used == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await reader.aclose()


def test_legacy_search_deadline_respects_existing_spacing_and_policy():
    from pullbox.services.locg_budget import Budget

    now = datetime.now(UTC)
    existing = now + timedelta(seconds=24)
    state = Budget.model_validate({"attempts": [now], "next_send": existing})
    assert state.search_available == existing
    state.trim(existing)
    assert state.search_available is None
    state.paused_until = now + timedelta(minutes=15)
    assert state.search_available == state.background_available == state.paused_until


async def test_provider_pause_and_bad_budget_fail_closed(sec_db, transport):
    _, get = transport
    get.side_effect = response({}, 429, {"retry-after": "2400"})
    for _ in range(2):
        with pytest.raises(LocgPausedError) as paused:
            await LocgPreviewReader(store=storage(sec_db)).series("Book")
        assert paused.value.seconds > 2350
    async with sec_db.begin() as db:
        row = (await db.scalars(select(Entry).where(Entry.provider_name == "locg"))).one()
        row.payload = {"attempts": "corrupt"}
    with pytest.raises(CatalogPreviewError):
        await LocgPreviewReader(store=storage(sec_db)).series("Book")
    get.assert_awaited_once()


async def test_revalidate_denial_keeps_good_values(linked, authenticated_client, sec_db, sec_app):
    reader, editor = linked
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=storage(sec_db))
    assert (await compare(authenticated_client, editor))["values"]["page_count"] == "28"
    reader.issue_details.side_effect = LocgDeniedError(403, "LOCG returned HTTP 403.")
    failed = await compare(authenticated_client, editor, locg_refresh=True)
    assert "403" in failed["notice"] and "last successful" in failed["notice"]
    assert failed["values"]["page_count"] == "28"
    assert (await compare(authenticated_client, editor))["values"]["page_count"] == "28"
    assert reader.issue_details.await_count == 2


async def test_manual_resume_is_bound_to_current_hold_and_preserves_quota(
    sec_db, sec_app, authenticated_client, transport
):
    factory, get = transport
    get.side_effect = response({}, 403, {"cf-mitigated": "challenge"})
    now = datetime.now(UTC)
    store = storage(sec_db, now=lambda: now)
    reader = LocgPreviewReader(store=store)
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=store)
    with pytest.raises(LocgDeniedError):
        await reader.series("Book")
    now += timedelta(seconds=10)
    state = await store.diagnostics()
    assert state.hold

    async def acknowledge(hold, confirmed):
        return await authenticated_client.post(
            "/api/v1/metadata/locg/resume",
            json={"hold": hold, "confirmed": confirmed},
            headers=csrf(authenticated_client),
        )

    assert (await acknowledge(state.hold, False)).status_code == 422
    assert (await acknowledge("0" * 32, True)).status_code == 409
    assert (await acknowledge(state.hold, True)).status_code == 200
    assert (await acknowledge(state.hold, True)).status_code == 409
    get.assert_awaited_once()
    assert (await store.diagnostics()).used == 1
    assert (await store.diagnostics()).next_available == now + timedelta(seconds=20)
    now += timedelta(seconds=20)
    get.side_effect = response(titles())
    await reader.series("Book")
    after = await store.diagnostics()
    assert after.used == 2 and after.last_status == 200 and after.challenge_confirmed is None
    assert factory.call_count == 2


async def test_artwork_resume_only_clears_current_artwork_hold(
    sec_db, sec_app, authenticated_client, proxy, monkeypatch
):
    from pullbox.core import metadata_proxy

    store = storage(sec_db)
    sec_app.state.locg_discovery = LocgDiscovery(AsyncMock(), store=store)
    await store.finish(await store.reserve("Search"), 403, hold=True)
    metadata = await store.diagnostics()
    started = await store.artwork.reserve(full=True, check_route=lambda: proxy)
    await store.artwork.finish(started, 401, pause=1200, valid=False)
    artwork = await store.artwork.diagnostics()

    async def resume(hold, confirmed=True):
        return await authenticated_client.post(
            "/api/v1/metadata/locg/resume",
            json={"scope": "artwork", "confirmed": confirmed, "hold": hold},
            headers=csrf(authenticated_client),
        )

    assert (await resume(artwork.hold, False)).status_code == 422
    assert (await resume(metadata.hold)).status_code == 409
    with monkeypatch.context() as patch:
        patch.setattr(metadata_proxy, "_active", None)
        assert (await resume(artwork.hold)).status_code == 409
    assert (await resume(artwork.hold)).status_code == 200
    assert (await resume(artwork.hold)).status_code == 409
    current = await store.artwork.diagnostics()
    assert current.hold is None and current.paused_until == artwork.paused_until
    assert current.total == 1
    assert await store.diagnostics() == metadata


async def test_missing_slugged_page_is_not_logged_as_success(sec_db, transport):
    _, get = transport
    get.side_effect = response({}, 404)
    store = storage(sec_db)
    reader = LocgPreviewReader(store=store)
    hit = Publication(id=4, title="Book #4", slug="book-4")
    assert await reader.issue_details(1, hit) is None
    status = await store.diagnostics()
    assert not status.hold and status.last_success is None and status.last_status == 404
    get.assert_awaited_once()


async def test_search_counts_and_editions_survive_restart_without_storing_query(sec_db):
    reader = AsyncMock()
    hit = SeriesHit(id=12, title="Example", cover_id=45)
    reader.series.return_value = SeriesPage(total=1, items=(hit,))
    reader.standard_series.return_value = SeriesPage(
        total=1, items=(hit.model_copy(update={"issue_count": 17}),)
    )
    reader.publications.return_value = PublicationPage(
        series_id=12, total=1, items=(Publication(id=50, title="Example Annual #1", cover_id=24),)
    )
    now = datetime.now(UTC)

    def start():
        return LocgDiscovery(reader, store=storage(sec_db, now=lambda: now))

    for query in ("Example", " EXAMPLE "):
        source = start()
        result = await source.search(query)
        assert result.groups[0].series.cover_id == 45
        assert result.groups[0].publications.items[0].cover_id == 24
        assert await source.series_counts(result.count_ticket) == {12: 17}
        now += timedelta(seconds=86399 if query == "Example" else 1)
    reader.series.assert_awaited_once()
    reader.standard_series.assert_awaited_once()
    reader.publications.assert_awaited_once()
    assert not (await start().search("Example", cached_only=True)).groups
    fresh = start()
    result = await fresh.search("Example")
    assert await fresh.series_counts(result.count_ticket) == {12: 17}
    assert (
        reader.series.await_count
        == reader.standard_series.await_count
        == reader.publications.await_count
        == 2
    )
    async with sec_db() as db:
        rows = (await db.scalars(select(Entry).where(Entry.provider_name == "locg"))).all()
        assert rows and all(
            not row.request and "example" not in row.cache_key.lower() for row in rows
        )


async def test_old_detail_uses_known_address_not_expired_values(
    linked, sec_db, sec_app, authenticated_client
):
    reader, editor = linked
    await release(sec_db)
    now = datetime.now(UTC)

    def restart():
        sec_app.state.locg_discovery = LocgDiscovery(reader, store=storage(sec_db, now=lambda: now))

    restart()
    await compare(authenticated_client, editor)
    from sqlalchemy import delete

    async with sec_db.begin() as db:
        await db.execute(delete(WhatsNewReleaseCache))
    now += timedelta(days=31)
    restart()
    reader.issue_details.return_value = reader.issue_details.return_value.model_copy(
        update={"page_count": 31}
    )
    fresh = await compare(authenticated_client, editor)
    assert fresh["values"]["page_count"] == "31"
    assert reader.issue_details.await_count == 2
    reader.catalog.assert_not_awaited()


async def test_concurrent_fetches_share_direct_lookup(linked, sec_db):
    await release(sec_db)
    reader, _ = linked
    service = LocgDiscovery(reader, store=storage(sec_db))
    args = SeriesHit(id=178012, title="Absolute Batman"), "18", "1511525", "binding"
    first, second = await asyncio.gather(service.editor_issue(*args), service.editor_issue(*args))
    assert first == second and first is not None
    reader.catalog.assert_not_awaited()
    reader.issue_details.assert_awaited_once()


async def test_catalog_reuse_does_not_extend_the_original_window(linked, sec_db):
    reader, _ = linked
    start = datetime.now(UTC)
    seconds = 0

    def restart():
        return LocgDiscovery(
            reader,
            store=storage(sec_db, now=lambda: start + timedelta(seconds=seconds)),
            clock=lambda: seconds,
        )

    parent = SeriesHit(id=178012, title="Absolute Batman")
    await restart().linked_catalog(parent, 1)
    seconds = 86399
    second = restart()
    await second.linked_catalog(parent, 1)
    reader.catalog.assert_awaited_once()
    seconds = 86400
    await second.linked_catalog(parent, 1)
    assert reader.catalog.await_count == 2


DIRECT = "https://leagueofcomicgeeks.com/comic/1511525/absolute-batman-18"


@pytest.mark.parametrize("binding", [None, "different-link"])
async def test_unbound_or_unrelated_cache_cannot_displace_linked_observation(
    linked, sec_db, sec_app, authenticated_client, binding
):
    reader, editor = linked
    store = storage(sec_db)
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=store)
    assert (await compare(authenticated_client, editor))["values"]["page_count"] == "28"
    parent, hit = reader.issue_details.await_args.args
    newer = reader.issue_details.return_value.model_copy(update={"page_count": 32})
    await store.save_detail(parent, hit, newer, store.now(), binding)
    assert (await store.detail(parent, "18", str(hit.id), binding))[1] == newer
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=store)
    opened = await authenticated_client.get(editor + "/sources")
    assert opened.json()["sources"][0]["values"]["page_count"] == "28"
    reader.issue_details.assert_awaited_once()


async def test_verified_address_outlives_all_disposable_caches(
    linked, sec_db, sec_app, authenticated_client
):
    from sqlalchemy import delete

    reader, editor = linked
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=storage(sec_db))
    assert (await compare(authenticated_client, editor))["values"]["page_count"] == "28"
    async with sec_db.begin() as db:
        claim = (await db.scalars(select(IssueExternalIdentity))).one()
        assert claim.resource_url == DIRECT
        assert claim.revision == 1
        await db.execute(delete(Entry))
        await db.execute(delete(IssueProviderObservation))
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=storage(sec_db))
    reader.reset_mock()
    await authenticated_client.get(editor + "/sources")
    assert not reader.mock_calls
    row = await compare(authenticated_client, editor)
    assert row["values"]["page_count"] == "28"
    reader.catalog.assert_not_awaited()
    reader.issue_details.assert_awaited_once()
    parent, hit = reader.issue_details.await_args.args
    assert (parent, hit.id, hit.slug) == (178012, 1511525, "absolute-batman-18")


@pytest.mark.parametrize(
    "bad",
    [
        DIRECT.replace("1511525", "123"),
        DIRECT + "?variant=2",
        DIRECT.replace("leagueofcomicgeeks.com", "other.test"),
        DIRECT + "/../../test",
        DIRECT.rsplit("/", 1)[0],
    ],
)
async def test_untrusted_address_never_preempts_the_catalog(
    linked, authenticated_client, sec_db, bad
):
    reader, editor = linked
    async with sec_db.begin() as db:
        (await db.scalars(select(IssueExternalIdentity))).one().resource_url = bad
    assert (await compare(authenticated_client, editor))["values"]["page_count"] == "28"
    reader.catalog.assert_awaited_once()
    async with sec_db() as db:
        assert await db.scalar(select(IssueExternalIdentity.resource_url)) == bad


async def test_unverified_page_does_not_store_an_address(linked, authenticated_client, sec_db):
    reader, editor = linked
    reader.issue_details.return_value = None
    assert not (await compare(authenticated_client, editor))["values"]
    async with sec_db() as db:
        assert await db.scalar(select(IssueExternalIdentity.resource_url)) is None


async def test_linked_issue_denial_can_resume_in_settings_without_another_request(
    linked, authenticated_client, sec_db, sec_app, transport
):
    async with sec_db.begin() as db:
        (await db.scalars(select(IssueExternalIdentity))).one().resource_url = DIRECT
    store = storage(sec_db)
    reader = LocgPreviewReader(store=store)
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=store)
    await store.finish(
        await store.reserve("Issue details"), 403, hold=True, challenge_confirmed=True
    )
    usage = await store.diagnostics()
    assert usage.hold
    with pytest.raises(LocgDeniedError):
        await store.reserve("Issue details")
    response = await authenticated_client.post(
        "/api/v1/metadata/locg/resume",
        json={"confirmed": True, "hold": usage.hold},
        headers=csrf(authenticated_client),
    )
    assert response.status_code == 200, response.text
    resumed = await store.diagnostics()
    assert not resumed.hold
    assert resumed.attempts == usage.attempts and resumed.next_send == usage.next_send
    transport[1].assert_not_awaited()


def test_prior_request_ledger_keeps_limits_and_pause():
    from pullbox.services.locg_budget import Budget

    now = datetime.now(UTC)
    usage = Budget.model_validate(
        {
            "hold": "a" * 32,
            "last_status": 403,
            "challenge_confirmed": True,
            "operation": "Issue details",
            "attempts": [now],
            "total": 1,
            "challenge_issue_id": 1511525,
            "browser_views": 2,
        }
    )
    assert usage.hold == "a" * 32 and usage.attempts == [now] and usage.total == 1
    assert usage.access_kind == "challenge"
    assert "browser_views" not in usage.model_dump()
    assert "challenge_issue_id" not in usage.model_dump()
