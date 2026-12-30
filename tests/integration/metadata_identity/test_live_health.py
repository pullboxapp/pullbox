"""Live monitor contracts with isolated databases and fake providers only."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from pullbox.config import get_settings
from pullbox.models.config import SystemConfig
from pullbox.providers.metadata.locg import LocgDiscovery, SeriesHit, SeriesPage
from pullbox.services.locg_cache import LocgStore


async def test_default_stagger_override_and_reset(identity_probe_db):
    from pullbox.core.health_schedule import LIVE_TASKS, hours_by_task
    from pullbox.core.scheduler import PullboxScheduler
    from tests.unit.test_config_api_branches import _call_update

    _, factory, _ = identity_probe_db
    assert len(LIVE_TASKS) == 5
    assert set(hours_by_task({}).values()) == {8}
    async with factory() as db:
        await _call_update(
            db,
            {
                "health_metadata_interval_hours": "12",
                "health_comicvine_interval_hours": "6",
                "health_locg_artwork_interval_hours": "14",
            },
        )
        cfg = {row.key: row.value for row in await db.scalars(select(SystemConfig))}
        hours = hours_by_task(cfg)
        assert hours["run_locg_health_check"] == 12
        assert hours["run_locg_artwork_health_check"] == 14
        assert hours["run_comicvine_health_check"] == 6
        await _call_update(db, {"health_locg_artwork_interval_hours": ""})
        cfg = {row.key: row.value for row in await db.scalars(select(SystemConfig))}
        assert hours_by_task(cfg)["run_locg_artwork_health_check"] == 12
    scheduler = PullboxScheduler()
    for task in LIVE_TASKS:
        scheduler.add_job(AsyncMock(), "interval", task_id=task, hours=8)
    now = datetime.now(UTC)
    scheduler.restore_health_schedule(now=now)
    times = {j.next_run_time for j in scheduler._scheduler.get_jobs()}
    assert len(times) == 5 and min(times) >= now + timedelta(hours=8)
    scheduler.apply_health_intervals(hours)
    assert scheduler._task_interval_seconds["run_locg_health_check"] == 12 * 3600


@pytest.mark.parametrize(
    "source,key",
    [("gcd_api_v2", "gcd_www_comics_org_api_token"), ("comicvine_api", "comicvine_api_key")],
)
async def test_recent_lookups_follow_provider_interval_and_revision(
    identity_probe_db, monkeypatch, source, key
):
    from pullbox.core.encryption import encrypt_secret
    from pullbox.core.health_schedule import INTERVAL_KEYS
    from pullbox.core.metadata_identity import MetadataSource
    from pullbox.models.health import HealthStatus
    from pullbox.models.metadata_source import MetadataSourceConfig
    from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
    from pullbox.schemas.metadata_sources import SourceOutcome, SourceStatus
    from pullbox.services import health_live as live

    _, factory, _ = identity_probe_db
    settings = get_settings().model_copy(update={"metadata_gcd_api_v2_enabled": True})
    now = datetime.now(UTC)
    async with factory.begin() as db:
        db.add(SystemConfig(key=key, value=encrypt_secret("dummy"), value_type="secret"))
        db.add(SystemConfig(key=INTERVAL_KEYS[source], value="12"))
        db.add(MetadataSourceConfig(source=source, enabled=True, priority=10, revision=5))
        db.add(
            Entry(
                provider_name=source,
                cache_kind="source-read-v1",
                cache_key="recent",
                request={"source": source, "revision": 5},
                payload={"status": "ok"},
                fetched_at=now - timedelta(hours=10),
                expires_at=now + timedelta(hours=5),
            )
        )
    cv = AsyncMock(return_value=[SimpleNamespace(status=HealthStatus.HEALTHY)])
    api = AsyncMock(
        return_value=SourceOutcome(source=MetadataSource(source), status=SourceStatus.OK)
    )
    monkeypatch.setattr(live, "run_health_refresh", cv)
    monkeypatch.setattr(live.MetadataSourceRegistry, "check", api)
    args = (source, factory, settings, None)
    assert not (await live.probe(*args)).attempted
    assert not cv.called and not api.called
    async with factory.begin() as db:
        row = await db.scalar(select(MetadataSourceConfig))
        row.revision = 6
    assert (await live.probe(*args)).attempted
    if source == "comicvine_api":
        cv.assert_awaited_once_with(component="comicvine")
        api.assert_not_called()
    else:
        api.assert_awaited_once_with(MetadataSource.GCD_API_V2)
        cv.assert_not_called()
        assert not (await live.probe(*args)).attempted
        assert (await live.probe(*args, manual=True)).attempted


@pytest.mark.parametrize(
    "ms,status", [(2000, "healthy"), (2001, "degraded"), (5000, "degraded"), (5001, "unhealthy")]
)
async def test_live_latency_survives_local_review_but_not_newer_evidence(
    identity_probe_db, monkeypatch, ms, status
):
    import httpx

    from pullbox.core import provider_timing
    from pullbox.core.encryption import encrypt_secret
    from pullbox.models.metadata_source import MetadataSourceConfig
    from pullbox.providers.metadata import sources
    from pullbox.services.diagnostic_service import _collect_health_history, _collect_health_status
    from pullbox.services.health_live import probe
    from pullbox.services.health_service import HealthService
    from tests.unit.test_gcd_api_v2 import source as stub

    _, factory, _ = identity_probe_db
    settings = get_settings().model_copy(
        update={"metadata_gcd_api_v2_enabled": True, "metadata_locg_experimental_enabled": False}
    )
    key = "gcd_api_v2"
    async with factory.begin() as db:
        db.add(
            SystemConfig(
                key="gcd_www_comics_org_api_token",
                value=encrypt_secret("dummy"),
                value_type="secret",
            )
        )
        db.add(MetadataSourceConfig(source=key, enabled=True, priority=10, revision=2))

    clock = [0.0]
    monkeypatch.setattr(provider_timing, "perf_counter", lambda: clock[0])

    def respond(request):
        clock[0] += ms / 1000
        return httpx.Response(200, json={"count": 0, "results": [], "next": None})

    monkeypatch.setattr(sources, "GcdApiV2Source", lambda token: stub(respond))
    result = await probe(key, factory, settings, None)
    assert result.state == status
    assert result.sample.response_time_ms == ms
    assert not (await probe(key, factory, settings, None)).attempted
    for sample in (result.sample, None):
        async with factory.begin() as db:
            [root] = await HealthService(settings).run_check(db, "metadata", sample=sample)
            check = next(c for c in root.sub_checks if c.check_name == key)
            assert check.status.value == status
            assert check.response_time_ms == ms
            assert "unavailable" not in check.message.lower()
            current = await _collect_health_status(db)
            assert any(r["check_name"] == key and r["response_time_ms"] == ms for r in current)
            history = await _collect_health_history(db)
            assert [
                r["response_time_ms"]
                for r in history
                if r["check_name"] == key and r["response_time_ms"]
            ] == [ms]

    async with factory.begin() as db:
        config = await db.scalar(select(MetadataSourceConfig))
        config.last_tested_at = datetime.now(UTC)
        await db.flush()
        [root] = await HealthService(settings).run_check(db, "metadata")
        check = next(c for c in root.sub_checks if c.check_name == key)
        assert check.response_time_ms is None and check.status.value == "healthy"


async def test_recent_comicvine_manual_check_skips_scheduled_check(identity_probe_db, monkeypatch):
    from pullbox.core.encryption import encrypt_secret
    from pullbox.models.metadata_source import MetadataSourceConfig
    from pullbox.providers.base import ProviderHealthResult, ProviderRegistry
    from pullbox.services import health_live as live
    from pullbox.services.health_service import HealthService

    _, factory, _ = identity_probe_db
    registry = ProviderRegistry()
    provider = SimpleNamespace(
        test_connection=AsyncMock(return_value=ProviderHealthResult(True, "OK", 6100))
    )
    registry.register_metadata_provider("comicvine", provider)
    async with factory.begin() as db:
        db.add(
            SystemConfig(
                key="comicvine_api_key", value=encrypt_secret("dummy"), value_type="secret"
            )
        )
        db.add(MetadataSourceConfig(source="comicvine_api", enabled=True, priority=1, revision=3))
        await db.flush()
        [outcome] = await HealthService(registry=registry).run_check(db, "comicvine")
        assert outcome.details["state"] == "unhealthy"
        assert "reachable" in outcome.actionable_guidance.lower()
    refresh = AsyncMock(return_value=[outcome])
    monkeypatch.setattr(live, "run_health_refresh", refresh)
    args = ("comicvine_api", factory, get_settings(), None)
    assert not (await live.probe(*args)).attempted
    refresh.assert_not_called()
    async with factory.begin() as db:
        row = await db.scalar(select(MetadataSourceConfig))
        row.revision = 4
    assert (await live.probe(*args)).attempted
    refresh.assert_awaited_once_with(component="comicvine")


async def test_independent_locg_checks_and_shared_budget(identity_probe_db, monkeypatch):
    from pullbox.core.metadata_scheduling import in_background_sync
    from pullbox.services import health_live as live

    _, factory, _ = identity_probe_db
    store = LocgStore(factory)
    settings = get_settings().model_copy(update={"metadata_locg_experimental_enabled": True})
    monkeypatch.setattr(live, "locg_enabled", lambda: True)
    from pullbox.core import provider_timing

    clock = [0.0]
    monkeypatch.setattr(provider_timing, "perf_counter", lambda: clock[0])

    async def series(query):
        assert query == "Absolute Superman" and in_background_sync()
        clock[0] += 25
        stamp = await store.reserve("Search")
        clock[0] += 2
        await store.finish(stamp, 200)
        return SeriesPage(items=(SeriesHit(id=178013, title=query),), total=1)

    async def cover(cover_id):
        assert cover_id == 1356696 and in_background_sync()
        clock[0] += 5
        stamp = await store.artwork.reserve(full=True, check_route=lambda: None)
        clock[0] += 6
        await store.artwork.finish(stamp, 200, pause=0, valid=True, request=None)
        return b"verified image"

    transport = SimpleNamespace(
        series=AsyncMock(side_effect=series), library_cover=AsyncMock(side_effect=cover)
    )
    discovery = LocgDiscovery(transport, store=store)

    async def probe(key, manual=False):
        return await live.probe(key, factory, settings, discovery, manual=manual)

    metadata = await probe("locg")
    assert metadata.attempted and metadata.sample.response_time_ms == 2000
    assert metadata.state == "healthy"
    transport.library_cover.assert_not_awaited()
    artwork = await probe("locg_artwork")
    assert artwork.attempted and artwork.sample.response_time_ms == 6000
    assert artwork.state == "unhealthy"
    assert "reachable" in artwork.message.lower()
    from pullbox.services import health_metadata
    from pullbox.services.health_service import HealthService

    monkeypatch.setattr(health_metadata, "locg_enabled", lambda: True)
    for sample in (metadata.sample, artwork.sample, None):
        async with factory.begin() as db:
            [root] = await HealthService(settings).run_check(db, "metadata", sample=sample)
            checks = {c.check_name: c for c in root.sub_checks}
            assert checks["locg"].response_time_ms == 2000
            if sample != metadata.sample:
                assert checks["locg_artwork"].response_time_ms == 6000
                assert checks["locg_artwork"].details["state"] == "unhealthy"
    for key in ("locg", "locg_artwork"):
        assert not (await probe(key)).attempted
        deferred = await probe(key, manual=True)
        assert not deferred.attempted and deferred.sample is None
    transport.series.assert_awaited_once()
    transport.library_cover.assert_awaited_once()
    assert (await store.diagnostics()).used == 1
    assert (await store.artwork.diagnostics()).total == 1


async def test_no_locg_calls_on_holds_reserve_or_disabled(identity_probe_db, monkeypatch):
    from pullbox.services import health_live as live
    from pullbox.services.locg_budget import BACKGROUND_LIMIT

    _, factory, _ = identity_probe_db
    store = LocgStore(factory)
    settings = get_settings().model_copy(update={"metadata_locg_experimental_enabled": True})
    transport = SimpleNamespace(series=AsyncMock(), library_cover=AsyncMock())
    discovery = LocgDiscovery(transport, store=store)
    for enabled in (False, True):
        monkeypatch.setattr(live, "locg_enabled", lambda enabled=enabled: enabled)
        if enabled:
            async with store._locked() as data:
                data.attempts = [datetime.now(UTC)] * BACKGROUND_LIMIT
            async with store.artwork._locked() as data:
                data.hold = "a" * 32
                data.last_status = 401
        for key in ("locg", "locg_artwork"):
            result = await live.probe(key, factory, settings, discovery, manual=False)
            assert not result.attempted
    transport.series.assert_not_awaited()
    transport.library_cover.assert_not_awaited()
