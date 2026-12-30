"""Health uses saved evidence, never a metadata fetch, for the source monitor."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from pullbox.api.deps import load_sidebar_health_counts
from pullbox.config import get_settings
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models.health import HealthIncident, HealthStatus
from pullbox.models.provider_cache import MetadataProviderCacheEntry
from pullbox.schemas.metadata_sources import (
    MetronQuota,
    QuotaWindow,
    SourceAccountRead,
    SourceStatus,
)
from pullbox.services.health_comicvine_checks import check_comicvine
from pullbox.services.health_service import HealthService
from pullbox.services.locg_budget import LocgLedger
from pullbox.services.metadata_discovery import describe_source_policies
from pullbox.services.metadata_sources import default_policy


@pytest.mark.parametrize("code", [107, 420, 429])
async def test_comicvine_throttle_is_a_wait_not_an_outage(code):
    response = SimpleNamespace(
        healthy=False, response_time_ms=1, message="Busy", details={"status_code": str(code)}
    )
    registry = SimpleNamespace(
        has_metadata_provider=lambda _: True,
        get_metadata_provider=lambda _: SimpleNamespace(
            test_connection=AsyncMock(return_value=response)
        ),
    )
    check = await check_comicvine(registry)
    assert check.details["state"] == "waiting"
    assert check.status == HealthStatus.UNKNOWN
    assert "unreachable" not in check.message.lower()


async def test_explicit_wait_is_not_a_task_failure_or_provider_outage(
    identity_probe_db, monkeypatch
):
    from pullbox.services.health_types import CheckOutcome, SubCheckOutcome
    from pullbox.tasks import health_task
    from pullbox.ui.health_data import _load_health_data

    _, factory, _ = identity_probe_db
    wait = CheckOutcome(
        "metadata",
        "sources",
        HealthStatus.UNKNOWN,
        "Cooldown",
        details={"state": "waiting"},
        sub_checks=(
            SubCheckOutcome(
                "locg",
                "LOCG metadata",
                HealthStatus.UNKNOWN,
                "Cooldown",
                details={"state": "waiting"},
            ),
        ),
    )
    monkeypatch.setattr(health_task, "run_health_refresh", AsyncMock(return_value=[wait]))
    assert (await health_task.run_metadata_health_check()).status == "completed"
    async with factory.begin() as db:
        await HealthService()._persist_outcomes(
            db, [CheckOutcome("database", "connectivity", HealthStatus.HEALTHY, "OK"), wait]
        )
        assert (await _load_health_data(db))[1] == "healthy"
        assert await HealthService.get_overall_status(db) == HealthStatus.HEALTHY
        wait.details = {}
        await HealthService()._persist_outcomes(db, [wait])
        assert (await _load_health_data(db))[1] == "unknown"
        assert await HealthService.get_overall_status(db) == HealthStatus.UNKNOWN


@pytest.mark.parametrize("days", [None, 3, 0])
async def test_direct_summary_needs_recent_evidence_without_changing_history(
    identity_probe_db, days
):
    import json

    from pullbox.api.v1 import health as api
    from pullbox.models.health import HealthCheckResult, HealthCurrentStatus
    from pullbox.services.health_types import CheckOutcome
    from pullbox.ui.health_data import _load_health_data

    _, factory, _ = identity_probe_db
    check = {"name": "Direct", "status": "healthy", "client_type": "direct_provider"}
    if days is not None:
        check["observed_at"] = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    async with factory.begin() as db:
        await HealthService()._persist_outcomes(
            db,
            [
                CheckOutcome(
                    "download_clients",
                    "connectivity",
                    HealthStatus.HEALTHY,
                    "Available",
                    details={"checks": [check]},
                )
            ],
        )
        expected = "healthy" if days == 0 else "unknown"
        [component], overall = await _load_health_data(db)
        assert component["status"] == overall == expected
        assert await HealthService.get_overall_status(db) == expected
        row = await db.scalar(select(HealthCurrentStatus))
        assert api._summary_row_to_component_detail(row).status == expected
        assert api._component_checks_from_summary_row(row)[0].status == expected
        assert row.status == HealthStatus.HEALTHY and not db.dirty
        assert json.loads((await db.scalar(select(HealthCheckResult))).details_json)["checks"] == [
            check
        ]


def test_first_metadata_review_is_local_and_does_not_start_external_checks():
    from pullbox.core.scheduler import PullboxScheduler

    scheduler = PullboxScheduler()
    now = datetime.now(UTC)
    for name in ("run_metadata_health_check", "run_comicvine_health_check"):
        scheduler.add_job(AsyncMock(), "interval", task_id=name, minutes=5)
    scheduler.restore_health_schedule(now=now)
    jobs = {job.id: getattr(job, "next_run_time", None) for job in scheduler._scheduler.get_jobs()}
    assert jobs["run_comicvine_health_check"] == now + timedelta(minutes=5)
    assert jobs["run_metadata_health_check"] == now + timedelta(seconds=15)


async def test_saved_metadata_checks_and_recovery(identity_probe_db, monkeypatch):
    from pullbox.services import health_metadata as metadata

    _, factory, _ = identity_probe_db
    now = datetime.now(UTC)
    deadline = now + timedelta(minutes=20)
    settings = get_settings().model_copy(update={"metadata_locg_experimental_enabled": True})
    monkeypatch.setattr(metadata, "locg_enabled", lambda: True)
    monkeypatch.setattr(metadata, "source_status", AsyncMock(return_value=[]))
    service = HealthService(settings=settings)
    async with factory.begin() as db:
        db.add(
            MetadataProviderCacheEntry(
                provider_name="locg",
                cache_kind=LocgLedger.kind,
                cache_key="shared",
                request={},
                payload={"hold": "a" * 32, "attempts": [], "last_status": 403},
                fetched_at=now,
                expires_at=now + timedelta(days=1),
            )
        )
    async with factory.begin() as db:
        [root] = await service.run_check(db, "metadata")
        assert root.status == HealthStatus.DEGRADED
        assert "LOCG" in root.message
        assert "a" * 32 not in str(root.details)
        assert await load_sidebar_health_counts(db) == (1, 0)
        row = await db.scalar(select(MetadataProviderCacheEntry))
        row.payload = {"attempts": [], "paused_until": deadline.isoformat(), "last_status": 429}
    async with factory.begin() as db:
        [root] = await service.run_check(db, "metadata")
        assert root.details["state"] == "waiting"
        assert await load_sidebar_health_counts(db) == (0, 0)
        incidents = list(await db.scalars(select(HealthIncident)))
        assert len(incidents) == 1 and incidents[0].resolved_at
        assert incidents[0].occurrence_count == 1
        assert (await db.scalar(select(MetadataProviderCacheEntry))).payload["last_status"] == 429


async def test_evidence_matches_revision_and_respects_active_account(
    identity_probe_db, monkeypatch
):
    from pullbox.services import health_metadata as metadata

    _, factory, _ = identity_probe_db
    now = datetime.now(UTC)
    policy = default_policy(MetadataSource.METRON_API)
    policy.enabled = policy.credential_configured = True
    policy.revision = 7
    policy.last_tested_at = now - timedelta(days=7)
    policy.last_status = SourceStatus.OK
    [item] = describe_source_policies([policy], gcd_api_enabled=True)
    monkeypatch.setattr(metadata, "source_status", AsyncMock(return_value=[item]))
    async with factory.begin() as db:
        entry = MetadataProviderCacheEntry(
            provider_name="metron_api",
            cache_kind="source-read-v1",
            cache_key="test",
            request={"revision": 6, "source": "metron_api"},
            payload={"status": "ok", "data": "private"},
            fetched_at=now,
            expires_at=now + timedelta(hours=1),
        )
        db.add(entry)
        await db.flush()

        async def check(expected):
            result = await metadata.check_metadata(db)
            source = result.sub_checks[0]
            assert source.details["state"] == expected
            assert "private" not in str(result)
            return source

        await check("not_checked")
        entry.request = {"revision": 7, "source": "metron_api"}
        await db.flush()
        assert (await check("healthy")).details["observed_at"] == now.isoformat()
        item.last_tested_at = datetime.now(UTC)
        item.last_status = SourceStatus.TIMEOUT
        await check("unavailable")
        deadline = now + timedelta(minutes=3)
        item.quota = MetronQuota(burst=QuotaWindow(limit=15, remaining=12, reset_at=deadline))
        item.last_status = SourceStatus.OK
        assert "12 of 15 left" in (await check("healthy")).message
        item.quota = MetronQuota(burst=QuotaWindow(limit=15, remaining=0, reset_at=deadline))
        assert (await check("waiting")).details["resume_at"] == deadline.isoformat()
        item.account = SourceAccountRead(
            status=SourceStatus.AUTHENTICATION_FAILED, retry_at=None, probe_until=None
        )
        await check("needs_attention")
        item.enabled = False
        await check("disabled")


async def test_changed_gcd_and_disabled_comicvine_are_not_probed(identity_probe_db, monkeypatch):
    from pullbox.services import health_metadata as metadata

    _, factory, _ = identity_probe_db
    gcd = default_policy(MetadataSource.GCD_LOCAL)
    gcd.enabled = True
    gcd.settings = gcd.settings.model_copy(update={"database_path": "/private/catalog"})
    cv = default_policy(MetadataSource.COMICVINE_API)
    cv.enabled = False
    items = describe_source_policies([gcd, cv], gcd_api_enabled=True)
    monkeypatch.setattr(metadata, "source_status", AsyncMock(return_value=items))
    monkeypatch.setattr(
        metadata,
        "active_snapshot",
        AsyncMock(return_value=SimpleNamespace(path="/private/catalog")),
    )
    monkeypatch.setattr(metadata, "_bounded_mounted_state", AsyncMock(return_value="changed"))
    probe = AsyncMock(side_effect=AssertionError("must not contact disabled provider"))
    registry = SimpleNamespace(
        has_metadata_provider=lambda _: True,
        get_metadata_provider=lambda _: SimpleNamespace(test_connection=probe),
    )
    async with factory.begin() as db:
        result = await metadata.check_metadata(db)
        assert result.sub_checks[0].details["state"] == "unavailable"
        assert "changed" in result.sub_checks[0].message and "/private" not in str(result)
        [outcome] = await HealthService(registry=registry).run_check(db, "comicvine")
        probe.assert_not_awaited()
        assert outcome.details["state"] == "disabled"
