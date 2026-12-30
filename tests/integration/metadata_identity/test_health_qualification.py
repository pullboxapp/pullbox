"""Offline qualification of saved Health states across the operator surfaces."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from pullbox.api.deps import load_sidebar_health_counts
from pullbox.config import get_settings
from pullbox.core.health_schedule import LIVE_TASKS
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models.provider_cache import MetadataProviderCacheEntry
from pullbox.providers.base import ProviderHealthResult, ProviderRegistry
from pullbox.schemas.metadata_sources import SourceAccountRead, SourceStatus
from pullbox.services import health_live, health_metadata
from pullbox.services.diagnostic_service import _collect_health_history, _collect_health_incidents
from pullbox.services.health_service import HealthService
from pullbox.services.health_signals import Signal
from pullbox.services.locg_budget import ArtworkLedger, LocgLedger
from pullbox.services.metadata_discovery import describe_source_policies
from pullbox.services.metadata_sources import default_policy
from pullbox.tasks import health_task, metadata_task
from pullbox.ui.health_data import _load_health_data
from pullbox.ui.health_settings import metadata_links


async def test_saved_source_failure_cooldown_and_recovery(identity_probe_db, monkeypatch):
    """Each stage is committed and read in a new session, like a page reload."""
    _, factory, _ = identity_probe_db
    settings = get_settings().model_copy(
        update={"metadata_locg_experimental_enabled": True, "metadata_gcd_api_v2_enabled": True}
    )
    now = datetime.now(UTC)
    deadline = now + timedelta(hours=1)
    policies = [default_policy(source) for source in MetadataSource]
    for policy in policies:
        policy.enabled = policy.credential_configured = True
    sources = {
        item.source.value: item for item in describe_source_policies(policies, gcd_api_enabled=True)
    }
    metron = sources["metron_api"]
    gcd = sources["gcd_api_v2"]
    metron.last_status = SourceStatus.AUTHENTICATION_FAILED
    gcd.last_status = SourceStatus.TIMEOUT
    metron.last_tested_at = gcd.last_tested_at = now
    path = "/do-not-disclose/catalog"
    local = sources["gcd_local"]
    local.settings = local.settings.model_copy(update={"database_path": path})
    catalog = SimpleNamespace(mounted_version=AsyncMock(return_value=None))
    mounted = AsyncMock(return_value="changed")
    monkeypatch.setattr(health_metadata, "locg_enabled", lambda: True)
    monkeypatch.setattr(
        health_metadata, "source_status", AsyncMock(return_value=list(sources.values()))
    )
    monkeypatch.setattr(health_metadata, "get_catalog_reader", lambda: catalog)
    monkeypatch.setattr(
        health_metadata, "active_snapshot", AsyncMock(return_value=SimpleNamespace(path=path))
    )
    monkeypatch.setattr(health_metadata, "_bounded_mounted_state", mounted)

    cv = AsyncMock(
        side_effect=[
            ProviderHealthResult(False, "Unauthorized", 12, {"status_code": "401"}),
            ProviderHealthResult(False, "Busy", 8, {"status_code": "429"}),
            ProviderHealthResult(True, "OK", 2000),
        ]
    )
    registry = ProviderRegistry()
    registry.register_metadata_provider("comicvine", SimpleNamespace(test_connection=cv))
    service = HealthService(settings, registry=registry)

    async def review(metadata, artwork):
        async with factory.begin() as db:
            for ledger, values in ((LocgLedger, metadata), (ArtworkLedger, artwork)):
                row = await db.scalar(
                    select(MetadataProviderCacheEntry).filter_by(
                        provider_name="locg", cache_kind=ledger.kind, cache_key="shared"
                    )
                )
                if row is None:
                    row = MetadataProviderCacheEntry(
                        provider_name="locg",
                        cache_kind=ledger.kind,
                        cache_key="shared",
                        request={},
                        fetched_at=now,
                        expires_at=deadline,
                    )
                    db.add(row)
                row.payload = {**ledger.initial, "last_attempt": now.isoformat(), **values}
        async with factory.begin() as db:
            await service.run_check(db, "comicvine")
            await service.run_check(db, "metadata")

    async def verify(available, counts, overall):
        async with factory() as db:
            links = await metadata_links(db)
            assert {key: link.label for key, link in links.items()} == available
            assert links["comicvine_api"].href == "/health/comicvine"
            for key in available.keys() - {"comicvine_api"}:
                assert links[key].href == f"/health/metadata#health-{key}"
            assert await load_sidebar_health_counts(db) == counts
            assert (await _load_health_data(db))[1] == overall
            assert (await HealthService.get_overall_status(db)).value == overall
            incidents = await _collect_health_incidents(db)
            assert len(incidents) == 2
            assert all(i["occurrence_count"] == 1 for i in incidents)
            assert all(bool(i["resolved_at"]) == (counts == (0, 0)) for i in incidents)
            exported = str((incidents, await _collect_health_history(db)))
            assert path not in exported and "a" * 32 not in exported

    await review({"last_status": 503}, {"hold": "a" * 32, "last_status": 401})
    await verify(
        {
            "comicvine_api": "Needs attention",
            "comicvine_local": "Unavailable",
            "gcd_local": "Unavailable",
            "gcd_api_v2": "Unavailable",
            "metron_api": "Needs attention",
            "locg": "Unavailable",
            "locg_artwork": "Needs attention",
        },
        (1, 1),
        "unhealthy",
    )

    catalog.mounted_version.return_value = "offline-catalog"
    mounted.return_value = "matches"
    gcd.enabled = False
    metron.account = SourceAccountRead(
        status=SourceStatus.RATE_LIMITED, retry_at=deadline, probe_until=None
    )
    cooldown = {"last_status": 429, "paused_until": deadline.isoformat()}
    success = {"last_status": 200, "last_success": now.isoformat()}
    await review(cooldown, success)
    await verify(
        {
            "comicvine_api": "Waiting",
            "comicvine_local": "Healthy",
            "gcd_local": "Healthy",
            "gcd_api_v2": "Disabled",
            "metron_api": "Waiting",
            "locg": "Waiting",
            "locg_artwork": "Healthy",
        },
        (0, 0),
        "unknown",
    )

    gcd.enabled = True
    metron.account = None
    gcd.last_status = metron.last_status = SourceStatus.OK
    await review(success, success)
    await verify(dict.fromkeys(health_metadata.SOURCE_LABELS, "Healthy"), (0, 0), "healthy")
    assert cv.await_count == 3


@pytest.mark.parametrize("task,source", LIVE_TASKS.items())
async def test_scheduled_and_manual_checks_do_not_duplicate_or_starve(
    task, source, identity_probe_db, monkeypatch
):
    """An in-flight probe must not be duplicated, and its lock must release on cancellation."""
    _, factory, _ = identity_probe_db
    monkeypatch.setattr(health_live, "get_session_factory", lambda: factory)
    monkeypatch.setattr(metadata_task, "scheduled_locg", lambda: None)
    monkeypatch.setattr(health_live, "_locks", {source: asyncio.Lock()})
    refresh = AsyncMock()
    monkeypatch.setattr(health_live, "run_health_refresh", refresh)
    started = asyncio.Event()
    calls = []

    async def probe(key, *args, manual):
        calls.append((key, manual))
        if len(calls) == 1:
            started.set()
            await asyncio.Event().wait()
        state = Signal.UNAVAILABLE if len(calls) == 2 else Signal.HEALTHY
        return health_live.ProbeResult(True, state, "Offline fixture")

    monkeypatch.setattr(health_live, "probe", probe)
    scheduled = getattr(health_task, task)
    running = asyncio.create_task(scheduled())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        skipped = await health_live.run_live_check(source, manual=True)
        assert not skipped.attempted and skipped.state == Signal.WAITING
        assert calls == [(source, False)]
        refresh.assert_not_awaited()
    finally:
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running

    assert (await scheduled()).status == "review"
    assert (await scheduled()).status == "completed"
    assert calls == [(source, False)] * 3
    assert refresh.await_count == (0 if source == "comicvine_api" else 2)


@pytest.mark.parametrize(
    ("component", "subject"), [("metadata", None), ("indexers", "1"), ("download_clients", "2")]
)
async def test_history_keeps_summary_only_failures_across_detailed_runs(
    component, subject, identity_probe_db
):
    import json

    from pullbox.api.v1.health import health_component_history
    from pullbox.models.health import HealthCheckResult, HealthStatus
    from pullbox.services.health_persistence import persist_health_outcomes
    from pullbox.services.health_types import CheckOutcome, SubCheckOutcome
    from pullbox.ui.health_component_history import load_health_component_histories
    from pullbox.ui.health_subject_history import load_health_subject_history

    _, factory, _ = identity_probe_db
    timeout = CheckOutcome(
        component, "summary", HealthStatus.UNHEALTHY, "Check timed out", subject_key=subject
    )
    recovered = CheckOutcome(
        component,
        "summary",
        HealthStatus.HEALTHY,
        "Recovered",
        subject_key=subject,
        sub_checks=(SubCheckOutcome("latency", "Latency", HealthStatus.HEALTHY, "OK"),),
    )
    for result in (timeout, recovered):
        async with factory.begin() as db:
            await persist_health_outcomes(db, [result])

    async def visible_count(db, search):
        if subject:
            view = await load_health_subject_history(
                db,
                component_key=component,
                subject_key=subject,
                page=1,
                sort="-checked_at",
                search=search,
            )
            return view.total_count
        histories = await load_health_component_histories(
            db,
            component_keys=(component,),
            detail_component_key=component,
            detail_history_page=1,
            detail_history_per_page=10,
            detail_history_sort="-checked_at",
            detail_history_search=search,
            current_time=datetime.now(UTC),
            relative_time_label=lambda *_: "now",
        )
        return histories.total_count_by_component[component]

    async with factory() as db:
        stored = list(await db.scalars(select(HealthCheckResult)))
        assert len(stored) == 3 and len({row.run_id for row in stored}) == 2
        assert any(row.message == "Check timed out" for row in stored)
        assert any(row["message"] == "Check timed out" for row in await _collect_health_history(db))
        [incident] = await _collect_health_incidents(db)
        assert incident["resolved_at"]
        response = await health_component_history(component, None, db, subject_key=subject)
        items = json.loads(response.body)["items"]
        details = {
            "api": sorted(item["message"] for item in items),
            "history": await visible_count(db, ""),
            "search": await visible_count(db, "timed out"),
        }
        assert details == {"api": ["Check timed out", "OK"], "history": 2, "search": 1}
        assert await visible_count(db, "Recovered") == 0


async def test_history_groups_only_exact_runs_before_paging(identity_probe_db):
    import json

    from pullbox.api.v1.health import health_component_history
    from pullbox.models.health import HealthCheckResult, HealthStatus
    from pullbox.ui.health_subject_history import load_health_subject_history

    _, factory, _ = identity_probe_db
    now = datetime.now(UTC)

    def row(name, run, *, summary=True, component="indexers", subject="1", age=0):
        return HealthCheckResult(
            component=component,
            subject_key=subject,
            check_name=name,
            status=HealthStatus.HEALTHY,
            checked_at=now - timedelta(minutes=age),
            is_summary=summary,
            run_id=run,
        )

    async with factory.begin() as db:
        db.add_all(
            [
                row("legacy", None, age=2),
                row("unrelated", "batch", age=1),
                row("peer", "batch", subject="2", summary=False, age=1),
                row("group", "batch", subject=None, summary=False, age=1),
                row("client", "batch", component="download_clients", summary=False, age=1),
                row("summary", "latest"),
                row("latency", "latest", summary=False),
                row("connectivity", "latest", summary=False),
            ]
        )

    async with factory() as db:
        pages = [
            await load_health_subject_history(
                db,
                component_key="indexers",
                subject_key="1",
                sort="-checked_at",
                search="",
                page=page,
                per_page=2,
            )
            for page in (1, 2)
        ]
        assert [page.total_count for page in pages] == [4, 4]
        assert [page.total_pages for page in pages] == [2, 2]
        names = [item.check_name for page in pages for item in page.rows]
        assert set(names[:2]) == {"latency", "connectivity"}
        assert names[2:] == ["unrelated", "legacy"]
        response = await health_component_history("indexers", None, db, limit=3, subject_key="1")
        assert [item["check_name"] for item in json.loads(response.body)["items"]] == names[:3]
