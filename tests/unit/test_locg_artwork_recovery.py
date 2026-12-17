"""Only synthetic CDN responses; no outbound requests or real cover files."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from pullbox.core import metadata_proxy
from pullbox.models import Series
from pullbox.providers.metadata.locg import CatalogPreviewError
from pullbox.providers.metadata.locg_reader import LocgPreviewReader
from pullbox.services.library_artwork import CoverQueue
from pullbox.services.locg_budget import ArtworkDeferredError, ArtworkLedger
from pullbox.services.locg_cache import LocgStore
from tests.unit.test_library_artwork import jpeg
from tests.unit.test_library_artwork import library as library
from tests.unit.test_locg_reader import proxy as proxy


@pytest.fixture
def artwork(library, proxy, monkeypatch, tmp_path):
    factory, sid, iid, folder = library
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
            headers={"content-type": "image/jpeg", "Retry-After": "1200"},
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


@pytest.mark.parametrize("code", [401, 403])
async def test_denial_requires_matching_confirmation_and_survives_restart(
    artwork, code, monkeypatch
):
    store, sid, _, _, restart, clock, requests, replies = artwork
    replies[0] = code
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
    assert state.hold and state.last_status == code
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


async def test_search_cache_hits_and_denial_are_shared_with_covers_not_metadata(artwork):
    store, sid, _, _, restart, clock, requests, replies = artwork
    replies[:] = [200, 403]
    reader, worker = restart()
    assert await reader.thumbnail(11)
    assert await reader.thumbnail(11)
    await reader.aclose()
    clock[0] += timedelta(seconds=4)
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
    clock[0] += timedelta(seconds=1)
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
    assert (await store.artwork.diagnostics()).hold
    assert (await worker.status(sid))["wait_reason"] == "access"
    await reader.aclose()
