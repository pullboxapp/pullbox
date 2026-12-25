"""Only synthetic CDN responses; no outbound requests or real cover files."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import structlog

from pullbox.core import metadata_proxy
from pullbox.models import Series
from pullbox.providers.metadata.locg import CatalogPage, CatalogPreviewError, Publication
from pullbox.providers.metadata.locg_reader import LocgPreviewReader
from pullbox.services.library_artwork import CoverQueue
from pullbox.services.locg_budget import ArtworkDeferredError, ArtworkLedger, ArtworkUsage
from pullbox.services.locg_cache import LocgStore
from tests.unit.test_library_artwork import jpeg
from tests.unit.test_library_artwork import library as library
from tests.unit.test_locg_reader import proxy as proxy


@pytest.fixture
def artwork(library, proxy, monkeypatch, tmp_path):
    factory, sid, iid, folder = library
    # An earlier API test may have reconfigured logging after the reader bound its logger.
    monkeypatch.setattr(
        "pullbox.providers.metadata.locg_reader.logger",
        structlog.wrap_logger(None, cache_logger_on_first_use=False),
    )
    clock = [datetime.now(UTC)]
    store = LocgStore(factory, now=lambda: clock[0])
    requests = []
    replies = [429, 200]

    def cdn(request):
        requests.append(request.url.path.split("/")[-1])
        code = replies.pop(0)
        return httpx.Response(
            code,
            stream=httpx.ByteStream(jpeg((320, 480)) if "medium-" in requests[-1] else jpeg()),
            headers={
                "content-type": "image/jpeg",
                **({"Retry-After": "1200"} if code in (429, 503) else {}),
            },
        )

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kw: httpx.MockTransport(cdn))
    monkeypatch.setattr(
        "pullbox.providers.metadata.locg_reader.get_settings", lambda: Mock(data_dir=tmp_path)
    )

    def restart():
        reader = LocgPreviewReader(
            store=LocgStore(factory, now=lambda: clock[0]), clock=lambda: clock[0].timestamp()
        )
        return reader, CoverQueue(factory, reader.library_cover)

    return store, sid, iid, folder, restart, clock, requests, replies


@pytest.mark.parametrize("code", [429, 503])
async def test_retry_after_preserves_untried_covers_across_restart(artwork, code):
    store, sid, iid, folder, restart, clock, requests, replies = artwork
    replies[0] = code
    reader, worker = restart()
    await worker.enqueue(await worker.preview(sid))
    await worker.drain()
    state = await worker.status(sid)
    assert (state["pending"], state["skipped"]) == (2, 0)
    assert not await worker.ensure(sid, iid)
    assert (folder / "series.jpg").read_bytes() == jpeg((156, 240))
    assert len(requests) == 1
    await reader.aclose()
    clock[0] += timedelta(seconds=1199)
    reader, worker = restart()
    await worker.drain()
    assert (await worker.status(sid))["pending"] == 2
    assert len(requests) == 1
    clock[0] += timedelta(seconds=1)
    await worker.drain()
    assert (await worker.status(sid))["saved"] == 2
    assert requests == ["large-7938850.jpg"] * 2
    assert (await store.diagnostics()).total == 0
    assert (await store.artwork.diagnostics()).total == 2
    await reader.aclose()


async def test_401_requires_matching_confirmation_and_survives_restart(artwork, monkeypatch):
    store, sid, _, _, restart, clock, requests, replies = artwork
    replies[0] = 401
    reader, worker = restart()
    await worker.enqueue(await worker.preview(sid))
    await worker.drain()
    assert (await worker.status(sid))["pending"] == 2
    await reader.aclose()
    clock[0] += timedelta(days=1)
    reader, worker = restart()
    assert not await store.artwork.resume("0" * 32)
    await worker.drain()
    assert await reader.thumbnail(25) is None
    assert len(requests) == 1
    assert not (await store.diagnostics()).hold
    state = await store.artwork.diagnostics()
    assert state.hold and state.last_status == 401
    monkeypatch.setattr(metadata_proxy, "_locg_enabled", False)
    assert (await worker.drain()).reason == "disabled"
    metadata_proxy.activate_locg(True)
    assert (await worker.drain()).reason == "access"
    assert len(requests) == 1
    assert await store.artwork.resume(state.hold)
    assert not await store.artwork.resume(state.hold)
    await worker.drain()
    assert (await worker.status(sid))["saved"] == 2
    assert len(requests) == 2
    await reader.aclose()


def test_legacy_403_access_hold_becomes_timed_wait_without_shortening_retry_after():
    now = datetime.now(UTC)
    until = now + timedelta(minutes=20)
    usage = ArtworkUsage(hold="a" * 32, last_status=403, paused_until=until)
    usage.trim(now)
    assert not usage.hold
    assert usage.gate().reason == "artwork_403" and usage.gate().until == until
    usage.trim(until)
    assert usage.gate() is None


async def test_403_without_persistent_store_also_retries_automatically(artwork):
    _, _, _, _, _, clock, requests, replies = artwork
    replies[:] = [403, 200]
    reader = LocgPreviewReader(clock=lambda: clock[0].timestamp())
    try:
        for elapsed in (0, 29):
            clock[0] += timedelta(seconds=elapsed)
            with pytest.raises(ArtworkDeferredError) as exc:
                await reader.library_cover(12)
            assert exc.value.reason == "artwork_403"
            assert len(requests) == 1
        clock[0] += timedelta(seconds=1)
        assert await reader.library_cover(12)
        assert len(requests) == 2
    finally:
        await reader.aclose()


async def test_403_retry_survives_restart_and_preserves_spacing(artwork):
    from sqlalchemy import select

    from pullbox.services.cover_files import clean_jpeg
    from pullbox.utilities.models import UtilityJob

    store, sid, _, folder, restart, clock, requests, replies = artwork
    replies[:] = [403, 403, 200]
    reader, worker = restart()
    await worker.queue_added(sid)
    for attempt in (1, 2):
        wait = await worker.drain()
        assert wait.reason == "artwork_403"
        assert wait.until == clock[0] + timedelta(seconds=30)
        assert not (await store.artwork.diagnostics()).hold
        status = await worker.status(sid)
        assert status["pending"] == status["waiting"] == 2
        assert status["skipped"] == 0
        async with store.factory() as db:
            job = (await db.scalars(select(UtilityJob))).one()
            assert "403" in job.sync_fields["status_message"]
            assert datetime.fromisoformat(job.sync_fields["resume_at"]) == wait.until
        await reader.aclose()
        clock[0] += timedelta(seconds=29)
        reader, worker = restart()
        await worker.drain()
        assert len(requests) == attempt
        clock[0] += timedelta(seconds=1)
    await worker.drain()
    assert (await worker.status(sid))["saved"] == 2
    assert (folder / "series.jpg").read_bytes() == clean_jpeg(jpeg())
    assert requests == ["large-7938850.jpg"] * 3
    usage = await store.artwork.diagnostics()
    assert usage.next_send == clock[0] + timedelta(seconds=5)
    assert not usage.paused_until and not usage.hold
    assert (await store.diagnostics()).total == 0
    await reader.aclose()


async def test_403_exhaustion_skips_shared_asset_without_another_request(artwork):
    from structlog.testing import capture_logs

    store, sid, _, folder, restart, clock, requests, replies = artwork
    replies[:] = [403, 403, 403, 200]
    reader, worker = restart()
    await worker.queue_added(sid)
    with capture_logs() as events:
        for _ in range(3):
            await worker.drain()
            clock[0] += timedelta(seconds=30)
    await reader.aclose()
    reader, worker = restart()
    await worker.drain()
    status = await worker.status(sid)
    assert status["skipped"] == 2 and not status["pending"]
    assert len(requests) == 3
    assert (folder / "series.jpg").read_bytes() == jpeg((156, 240))
    logged = [e for e in events if e["event"] == "locg_artwork_response"]
    assert [e["attempt"] for e in logged] == [1, 2, 3]
    assert logged[-1]["exhausted"] and logged[-1]["image_id"] == 7938850
    assert not (await store.artwork.diagnostics()).hold
    assert await reader.library_cover(86)
    await reader.aclose()


async def test_distinct_403s_back_off_then_recover(artwork):
    store, _, _, _, restart, clock, requests, replies = artwork
    replies[:] = [403, 403, 403, 200, 403]
    reader, _ = restart()
    for image, delay in ((12, 30), (13, 300), (13, 600)):
        with pytest.raises(ArtworkDeferredError) as exc:
            await reader.library_cover(image)
        assert exc.value.until == clock[0] + timedelta(seconds=delay)
        clock[0] += timedelta(seconds=delay)
    assert await reader.library_cover(13)
    clock[0] += timedelta(seconds=5)
    with pytest.raises(ArtworkDeferredError) as exc:
        await reader.library_cover(14)
    assert exc.value.until == clock[0] + timedelta(seconds=30)
    assert len(requests) == 5 and not (await store.artwork.diagnostics()).hold
    await reader.aclose()


async def test_search_cache_hits_and_denial_are_shared_with_covers_not_metadata(artwork):
    store, sid, _, _, restart, clock, requests, replies = artwork
    replies[:] = [200, 403]
    reader, worker = restart()
    assert await reader.thumbnail(11)
    assert await reader.thumbnail(11)
    await reader.aclose()
    clock[0] += timedelta(seconds=5)
    reader, worker = restart()
    assert await reader.thumbnail(11)
    assert not await reader.thumbnail(12)
    await worker.enqueue(await worker.preview(sid))
    await worker.drain()
    assert (await worker.status(sid))["pending"] == 2
    assert await reader.thumbnail(11)
    assert requests == ["medium-11.jpg", "medium-12.jpg"]
    state = await store.artwork.diagnostics()
    assert state.total == state.thumbnails == 2
    assert state.cache_hits == 3
    assert (await store.diagnostics()).total == 0
    await reader.aclose()


async def test_cancel_while_waiting_never_restarts_or_overwrites(artwork):
    _, sid, _, folder, restart, clock, requests, _ = artwork
    reader, worker = restart()
    await worker.enqueue(await worker.preview(sid))
    await worker.drain()
    await worker.cancel(sid)
    clock[0] += timedelta(days=1)
    await worker.drain()
    state = await worker.status(sid)
    assert state["cancelled"] and not state["pending"] and not state.get("waiting")
    assert len(requests) == 1
    assert (folder / "series.jpg").read_bytes() == jpeg((156, 240))
    await reader.aclose()


async def test_existing_access_hold_is_adopted_once_without_a_request(artwork):
    from sqlalchemy import select

    from pullbox.services.library_artwork import _work
    from pullbox.services.operation_activity import list_operation_activity
    from pullbox.utilities.models import JobState, UtilityJob

    store, sid, _, _, restart, _, requests, _ = artwork
    started = await store.artwork.reserve(full=True, check_route=Mock())
    await store.artwork.finish(started, 401, pause=900, valid=False)
    reader, worker = restart()
    async with store.factory.begin() as db:
        from pullbox.models.provider_cache import MetadataProviderCacheEntry

        now = datetime.now(UTC)
        db.add(
            MetadataProviderCacheEntry(
                provider_name="artwork",
                cache_kind="library-artwork-v1",
                cache_key=str(sid),
                fetched_at=now,
                expires_at=now + timedelta(days=1),
                request={"active": True, "waiting_only": True},
                payload={
                    "waiting": [0],
                    "pending": [[0, "legacy"]],
                    "total": 1,
                    "locg_only": [0],
                    "saved": 0,
                    "skipped": 0,
                    "cancelled": False,
                    "wait_reason": "access",
                },
            )
        )
    await worker.restore_jobs()
    await worker.restore_jobs()
    async with store.factory() as db:
        job = (await db.scalars(select(UtilityJob))).one()
        assert job.state == JobState.RUNNING
        assert "Resume artwork" in job.sync_fields["status_message"]
        assert job.id == (await db.scalar(_work(sid))).payload["job_id"]
        activity = await list_operation_activity(db)
        assert activity.active_count == 1 and activity.spinner_count == 0
    await worker.control(sid, job.id, "pause")
    await worker.control(sid, job.id, "resume")
    assert (await store.artwork.diagnostics()).hold and not requests
    await reader.aclose()


async def test_confirming_access_during_cooldown_updates_parked_jobs(artwork):
    from sqlalchemy import select

    from pullbox.utilities.models import UtilityJob

    store, sid, _, _, restart, _, requests, replies = artwork
    replies[:] = [401]
    reader, worker = restart()
    await worker.queue_added(sid)
    await worker.drain()
    state = await store.artwork.diagnostics()
    assert (await worker.status(sid))["wait_reason"] == "access"
    assert state.hold and await store.artwork.resume(state.hold)
    drained = asyncio.Event()
    drain = worker.drain

    async def observe(wait):
        result = await drain(wait)
        drained.set()
        return result

    worker.drain = observe
    worker.start()
    try:
        await asyncio.wait_for(drained.wait(), 5)
        current = await worker.status(sid)
        assert current["wait_reason"] == "cooldown"
        assert datetime.fromisoformat(current["retry_at"]) == state.paused_until
        assert current["waiting"] == current["pending"] == 2
        async with store.factory() as db:
            job = (await db.scalars(select(UtilityJob))).one()
            assert "cooldown" in job.sync_fields["status_message"]
            assert "Resume artwork" not in job.sync_fields["status_message"]
        assert len(requests) == 1
    finally:
        await worker.close()
        await reader.aclose()


async def test_absent_cover_is_not_a_rate_limit(artwork):
    _, sid, _, _, restart, _, requests, replies = artwork
    replies[:] = [404]
    reader, worker = restart()
    await worker.queue_series_cover(sid)
    await worker.drain()
    state = await worker.status(sid)
    assert (state["pending"], state["skipped"]) == (0, 1)
    assert len(requests) == 1
    await reader.aclose()


async def test_missing_primary_skips_queued_and_visible_covers_until_refresh(artwork):
    store, sid, iid, folder, restart, _, requests, replies = artwork
    reader, worker = restart()
    replies[:] = [200]
    assert await worker.queue_added(sid) == 2
    issue = Publication(id=7938850, title="Absolute Superman #1")
    variant = Publication(id=500, title="Cover B", variant_of=issue.id, cover_id=500)
    page = CatalogPage(series_id=178013, offset=0, items=(issue, variant))
    await store.save_page(page, "first")
    assert not (await worker.preview(sid)).repairs
    await worker.drain()
    assert (await worker.status(sid))["skipped"] == 2
    assert not await worker.ensure(sid, iid)
    assert not await worker.queue_series_cover(sid)
    assert not requests
    assert (folder / "series.jpg").read_bytes() == jpeg((156, 240))
    assert not (await store.artwork.diagnostics()).hold

    available = issue.model_copy(update={"cover_id": issue.id})
    await store.save_page(page.model_copy(update={"items": (available,)}), "next")
    assert await worker.queue_added(sid) == 2
    await worker.drain()
    assert (await worker.status(sid))["saved"] == 2
    assert requests == ["large-7938850.jpg"]
    await reader.aclose()


async def test_missing_artwork_is_scoped_to_exact_parent_and_source(artwork, monkeypatch):
    store, sid, _, _, restart, _, requests, _ = artwork
    reader, worker = restart()
    issue = Publication(id=7938850, title="Absolute Superman #1")
    other = CatalogPage(series_id=999, offset=0, items=(issue,))
    await store.save_page(other, "other")
    assert len((await worker.preview(sid)).repairs) == 2
    async with store.factory.begin() as db:
        (await db.get(Series, sid)).cover_url = "https://comicvine.gamespot.com/a.jpg"
    await store.save_page(other.model_copy(update={"series_id": 178013}), "first")
    source = AsyncMock(return_value=jpeg())
    monkeypatch.setattr("pullbox.services.cover_sources.ProviderArtworkClient.fetch_cover", source)
    assert await worker.queue_added(sid) == 1
    await worker.drain()
    assert (await worker.status(sid))["saved"] == 1
    source.assert_awaited_once()
    assert not requests
    await reader.aclose()


@pytest.mark.parametrize(
    ("status", "header", "seconds"),
    [(401, "12", 300), (403, "12", 30), (403, "1200", 1200), (429, "12", 300), (503, "12", 300)],
)
async def test_artwork_cooldown_without_shortening_access_hold(
    artwork, monkeypatch, status, header, seconds
):
    store, _, _, _, restart, clock, _, _ = artwork
    reader, _ = restart()
    monkeypatch.setattr(
        httpx,
        "AsyncHTTPTransport",
        lambda **kw: httpx.MockTransport(
            lambda request: httpx.Response(status, headers={"Retry-After": header})
        ),
    )
    with pytest.raises(ArtworkDeferredError):
        await reader.library_cover(7938850)
    usage = await store.artwork.diagnostics()
    assert usage.paused_until == clock[0] + timedelta(seconds=seconds)
    clock[0] += timedelta(seconds=seconds)
    usage = await store.artwork.diagnostics()
    assert not usage.paused_until
    assert bool(usage.hold) == (status == 401)
    await reader.aclose()


@pytest.mark.parametrize(
    "body, missing",
    [
        (b"<Error><Code>NoSuchKey</Code><Key>comics/covers/large-7938850.jpg</Key></Error>", True),
        (b"<Error><Code>AccessDenied</Code><Message>private-response</Message></Error>", False),
        (b"<Error><Code>NoSuchKey</Code><Key>different.jpg</Key></Error>", False),
        (b"<html>NoSuchKey</html>", False),
        (b"x" * 9000, False),
    ],
)
async def test_artwork_denial_requires_exact_missing_key(artwork, monkeypatch, body, missing):
    from structlog.testing import capture_logs

    store, sid, _, _, restart, _, _, _ = artwork
    reader, worker = restart()
    monkeypatch.setattr(
        httpx,
        "AsyncHTTPTransport",
        lambda **kw: httpx.MockTransport(
            lambda request: httpx.Response(
                403, headers={"Content-Type": "application/xml"}, stream=httpx.ByteStream(body)
            )
        ),
    )
    await worker.queue_series_cover(sid)
    with capture_logs() as logs:
        await worker.drain()
    usage = await store.artwork.diagnostics()
    assert usage.last_status == 403 and usage.total == 1
    assert not usage.hold
    assert bool(usage.paused_until) == (not missing)
    assert (await worker.status(sid))["skipped"] == int(missing)
    assert usage.last_request.image_id == 7938850
    assert usage.last_request.route == "Metadata proxy"
    assert usage.last_request.kind == "Cover"
    assert usage.last_request.series_id == sid and usage.last_request.issue_id is None
    assert usage.last_request.result == ("Missing image" if missing else "Access denied")
    [event] = [item for item in logs if item["event"] == "locg_artwork_response"]
    assert event["http_status"] == 403 and event["image_id"] == 7938850
    assert event["series_id"] == sid and event["route"] == "Metadata proxy"
    for private in ("private-response", "proxy.test", "test-password", "https://"):
        assert private not in str(event) and private not in usage.model_dump_json()
    await reader.aclose()


async def test_held_artwork_uses_next_verified_provider(artwork, monkeypatch):
    from pullbox.services import cover_sources

    store, sid, _, folder, restart, _, requests, replies = artwork
    replies[:] = [403]
    reader, worker = restart()
    async with store.factory.begin() as db:
        (await db.get(Series, sid)).cover_url = "https://comicvine.gamespot.com/a.jpg"
    ordered = cover_sources.ordered
    monkeypatch.setattr(
        cover_sources,
        "ordered",
        lambda items, policies: tuple(
            sorted(ordered(items, policies), key=lambda c: c.provider != "locg")
        ),
    )
    source = AsyncMock(return_value=jpeg())
    monkeypatch.setattr(cover_sources.ProviderArtworkClient, "fetch_cover", source)
    await worker.queue_added(sid)
    await worker.drain()
    state = await worker.status(sid)
    assert state["saved"] == state["waiting"] == 1
    assert not state["skipped"] and (folder / "series.jpg").read_bytes() == jpeg()
    source.assert_awaited_once()
    assert (await store.artwork.diagnostics()).paused_until and len(requests) == 1
    await reader.aclose()


async def test_disabled_reader_preserves_waiting_repairs_and_allows_other_providers(
    artwork, monkeypatch
):
    store, sid, _, _, restart, _, requests, _ = artwork
    reader, worker = restart()
    await worker.queue_added(sid)
    await worker.drain()
    await reader.aclose()
    worker = CoverQueue(store.factory)
    async with store.factory.begin() as db:
        other = Series(
            title="Other", sort_title="other", cover_url="https://comicvine.gamespot.com/a.jpg"
        )
        db.add(other)
    source = AsyncMock(return_value=jpeg())
    monkeypatch.setattr("pullbox.services.cover_sources.ProviderArtworkClient.fetch_cover", source)
    await worker.queue_added(other.id)
    await worker.drain()
    assert (await worker.status(other.id))["saved"] == 1
    assert (await worker.status(sid))["pending"] == 2
    assert len(requests) == 1


async def test_disabling_live_access_parks_queued_covers_until_enabled(artwork, monkeypatch):
    store, sid, iid, folder, restart, _, requests, replies = artwork
    reader, worker = restart()
    await worker.queue_added(sid)
    monkeypatch.setattr(metadata_proxy, "_locg_enabled", False)
    wait = await worker.drain()
    assert wait and wait.reason == "disabled" and wait.until is None
    state = await worker.status(sid)
    assert state["pending"] == state["waiting"] == 2 and not state["skipped"]
    assert not (await worker.preview(sid)).repairs
    assert not await worker.queue_series_cover(sid)
    assert not await worker.ensure(sid, iid)
    assert not requests and (await store.artwork.diagnostics()).total == 0
    assert (folder / "series.jpg").read_bytes() == jpeg((156, 240))
    replies[:] = [200]
    metadata_proxy.activate_locg(True)
    await worker.drain()
    assert (await worker.status(sid))["saved"] == 2
    assert requests == ["large-7938850.jpg"]
    await reader.aclose()


async def test_disable_does_not_invalidate_mixed_cover_repairs(artwork, monkeypatch):
    store, sid, _, _, restart, _, requests, _ = artwork
    reader, worker = restart()
    async with store.factory.begin() as db:
        (await db.get(Series, sid)).cover_url = "https://comicvine.gamespot.com/a.jpg"
    source = AsyncMock(return_value=jpeg())
    monkeypatch.setattr("pullbox.services.cover_sources.ProviderArtworkClient.fetch_cover", source)
    await worker.queue_added(sid)
    monkeypatch.setattr(metadata_proxy, "_locg_enabled", False)
    await worker.drain()
    state = await worker.status(sid)
    assert state["saved"] == state["pending"] == state["waiting"] == 1
    assert state["wait_reason"] == "disabled"
    source.assert_awaited_once()
    assert not requests
    await reader.aclose()


@pytest.mark.parametrize("found", [True, False])
async def test_enabling_locg_does_not_expand_an_approved_cover_plan(artwork, monkeypatch, found):
    store, sid, _, _, restart, _, requests, _ = artwork
    reader, worker = restart()
    async with store.factory.begin() as db:
        (await db.get(Series, sid)).cover_url = "https://comicvine.gamespot.com/a.jpg"
    source = AsyncMock(return_value=jpeg() if found else None)
    monkeypatch.setattr("pullbox.services.cover_sources.ProviderArtworkClient.fetch_cover", source)
    monkeypatch.setattr(metadata_proxy, "_locg_enabled", False)
    assert await worker.queue_added(sid) == 1
    metadata_proxy.activate_locg(True)
    await worker.drain()
    state = await worker.status(sid)
    assert state["saved" if found else "skipped"] == 1 and not state["pending"]
    source.assert_awaited_once()
    assert not requests
    await reader.aclose()


async def test_queue_wakes_itself_after_cooldown(library):
    factory, sid, _, _ = library
    attempts = []

    async def source(_):
        attempts.append(datetime.now(UTC))
        if len(attempts) == 1:
            raise ArtworkDeferredError("cooldown", attempts[0] + timedelta(milliseconds=350))
        return jpeg()

    worker = CoverQueue(factory, source)
    await worker.queue_added(sid)
    worker.start()
    try:
        async with asyncio.timeout(5):
            while (await worker.status(sid))["pending"]:
                await asyncio.sleep(0.05)
        assert len(attempts) == 2
        assert attempts[1] - attempts[0] >= timedelta(milliseconds=350)
        assert (await worker.status(sid))["saved"] == 2
    finally:
        await worker.close()


async def test_metadata_denial_blocks_artwork_without_using_artwork_budget(artwork):
    store, sid, _, _, restart, _, requests, _ = artwork
    await store.finish(await store.reserve("Search"), 403, hold=True)
    reader, worker = restart()
    await worker.queue_added(sid)
    await worker.drain()
    assert (await worker.status(sid))["wait_reason"] == "metadata"
    assert (await store.artwork.diagnostics()).total == 0
    assert not requests
    await reader.aclose()


async def test_active_slot_and_response_spacing_survive_restart(artwork):
    store, _, _, _, _, clock, _, _ = artwork
    ledger = store.artwork
    started = await ledger.reserve(full=True, check_route=Mock())
    with pytest.raises(ArtworkDeferredError) as caught:
        await store.artwork.reserve(full=False, check_route=Mock())
    assert caught.value.until > clock[0]
    await ledger.finish(started, 200, pause=0, valid=True)
    clock[0] += timedelta(seconds=4)
    with pytest.raises(ArtworkDeferredError):
        await store.artwork.reserve(full=False, check_route=Mock())
    clock[0] += timedelta(seconds=1)
    await store.artwork.reserve(full=False, check_route=Mock())
    assert (await ledger.diagnostics()).total == 2


async def test_denial_write_failure_retries_only_local_record(artwork, monkeypatch):
    store, sid, _, _, restart, clock, requests, replies = artwork
    replies[0] = 403
    reader, worker = restart()
    await worker.queue_added(sid)
    with monkeypatch.context() as patch:
        patch.setattr(
            ArtworkLedger, "finish", AsyncMock(side_effect=CatalogPreviewError("unavailable"))
        )
        await worker.drain()
        assert (await worker.status(sid))["wait_reason"] == "history"
    clock[0] += timedelta(minutes=1)
    await worker.drain()
    assert len(requests) == 1
    assert not (await store.artwork.diagnostics()).hold
    assert (await worker.status(sid))["wait_reason"] == "artwork_403"
    await reader.aclose()
