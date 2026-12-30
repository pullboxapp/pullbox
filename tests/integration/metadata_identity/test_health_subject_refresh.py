"""An individual recheck cannot behave like a full component sweep."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from pullbox.models.client import DownloadClientConfig
from pullbox.models.config import SystemConfig
from pullbox.models.download import DownloadClientType
from pullbox.models.health import (
    HealthCheckResult,
    HealthCurrentStatus,
    HealthIncident,
    HealthStatus,
)
from pullbox.models.indexer import IndexerConfig, IndexerType
from pullbox.services import health_runtime
from pullbox.services.health_service import HealthService
from pullbox.services.health_types import CheckOutcome, SubCheckOutcome


def _outcome(component, key, status):
    return CheckOutcome(
        component,
        "summary",
        status,
        "Connection checked",
        subject_key=key,
        subject_label=f"Service {key}",
        sub_checks=(SubCheckOutcome("api", "API", status, "Checked"),),
        actionable_guidance="Check the saved connection."
        if status == HealthStatus.UNHEALTHY
        else "",
    )


@pytest.mark.parametrize("component", ["indexers", "download_clients"])
async def test_recheck_one_then_recover_other(identity_probe_db, monkeypatch, component):
    _, factory, _ = identity_probe_db
    monkeypatch.setattr(health_runtime, "get_session_factory", lambda: factory)
    async with factory.begin() as db:
        for i in (1, 2, 3):
            args = dict(
                id=i, name=f"Service {i}", url=f"https://service-{i}.invalid", enabled=i != 3
            )
            if component == "indexers":
                db.add(IndexerConfig(**args, indexer_type=IndexerType.NEWZNAB, api_key=""))
            else:
                db.add(DownloadClientConfig(**args, client_type=DownloadClientType.SABNZBD))
        await db.flush()
        await HealthService._persist_outcomes(
            db,
            [
                CheckOutcome(component, "connectivity", HealthStatus.UNHEALTHY, "Failed"),
                _outcome(component, "1", HealthStatus.UNHEALTHY),
                _outcome(component, "2", HealthStatus.UNHEALTHY),
            ],
        )

    async def other_status():
        async with factory() as db:
            rows = (
                await db.execute(
                    select(
                        HealthCurrentStatus.checked_at,
                        HealthCurrentStatus.run_id,
                        HealthCurrentStatus.status,
                    )
                    .where(HealthCurrentStatus.subject_key == "2")
                    .order_by(HealthCurrentStatus.id)
                )
            ).all()
            count = list(
                await db.scalars(
                    select(HealthCheckResult.id).where(HealthCheckResult.subject_key == "2")
                )
            )
            incidents = (
                await db.execute(
                    select(HealthIncident.occurrence_count, HealthIncident.resolved_at).where(
                        HealthIncident.subject_key == "2"
                    )
                )
            ).all()
            return rows, count, incidents

    first = await other_status()
    assert len(first[0]) == len(first[1]) == 2
    assert first[2] == [(1, None)]
    calls = []

    async def fake(self, config, *args):
        calls.append(config.id)
        return _outcome(component, str(config.id), HealthStatus.HEALTHY)

    monkeypatch.setattr(HealthService, "_check_indexer_subject", fake)
    monkeypatch.setattr(HealthService, "_check_download_client_subject", fake)
    for key in ("3", "none", "0", "-1", "01", "123456789123456789123456789"):
        assert await health_runtime.run_subject_refresh(component, key) is None
    assert not calls
    result = await health_runtime.run_subject_refresh(component, "1")
    assert result.status == "healthy" and calls == [1]
    assert await other_status() == first
    async with factory() as db:
        assert (await HealthService.get_overall_status(db)).value == "degraded"
    await health_runtime.run_subject_refresh(component, "2")
    assert calls == [1, 2]
    async with factory() as db:
        assert (await HealthService.get_overall_status(db)).value == "healthy"
        assert not list(
            await db.scalars(select(HealthIncident.id).where(HealthIncident.resolved_at.is_(None)))
        )


@pytest.mark.parametrize("manager", ["prowlarr", "jackett"])
async def test_recheck_manager_only(identity_probe_db, monkeypatch, manager):
    _, factory, _ = identity_probe_db
    monkeypatch.setattr(health_runtime, "get_session_factory", lambda: factory)
    async with factory.begin() as db:
        db.add_all(
            [
                SystemConfig(key=f"{manager}_url", value="https://example.invalid"),
                SystemConfig(key=f"{manager}_api_key", value="test"),
            ]
        )
    loader = AsyncMock(return_value=("https://example.invalid", "test"))
    probe = AsyncMock(return_value=_outcome("indexers", manager, HealthStatus.UNHEALTHY))
    monkeypatch.setattr(HealthService, f"_load_{manager}_subject_config", loader)
    monkeypatch.setattr(HealthService, f"_check_{manager}_subject", probe)
    result = await health_runtime.run_subject_refresh("indexers", manager)
    assert result.subject_key == manager
    probe.assert_awaited_once()
    async with factory() as db:
        assert (
            await db.scalar(
                select(HealthCurrentStatus.details_json).where(
                    HealthCurrentStatus.subject_key == manager,
                    HealthCurrentStatus.is_summary.is_(True),
                )
            )
        ).find("Check the saved connection.") >= 0
    assert await health_runtime.run_subject_refresh("download_clients", manager) is None


async def test_recheck_respects_failed_manager_without_checking_peers(
    identity_probe_db, monkeypatch
):
    from pullbox.models.indexer import IndexerSource
    from pullbox.services.health_persistence import persist_health_outcomes

    _, factory, _ = identity_probe_db
    monkeypatch.setattr(health_runtime, "get_session_factory", lambda: factory)
    async with factory.begin() as db:
        db.add(
            IndexerConfig(
                id=7,
                name="Managed",
                indexer_type=IndexerType.TORZNAB,
                url="https://offline.invalid",
                source=IndexerSource.PROWLARR,
                api_key="",
                enabled=True,
            )
        )
        db.add_all(
            [
                SystemConfig(key="prowlarr_url", value="https://offline.invalid"),
                SystemConfig(key="prowlarr_api_key", value="test"),
            ]
        )
        await persist_health_outcomes(
            db, [_outcome("indexers", "prowlarr", HealthStatus.UNHEALTHY)]
        )
    probe = AsyncMock(return_value=_outcome("indexers", "7", HealthStatus.HEALTHY))
    monkeypatch.setattr(HealthService, "_check_indexer_subject", probe)
    result = await health_runtime.run_subject_refresh("indexers", "7")
    probe.assert_not_awaited()
    assert result.status == HealthStatus.UNKNOWN
    assert "Prowlarr" in result.actionable_guidance
    async with factory.begin() as db:
        await persist_health_outcomes(db, [_outcome("indexers", "prowlarr", HealthStatus.HEALTHY)])
    await health_runtime.run_subject_refresh("indexers", "7")
    probe.assert_awaited_once()


async def test_recheck_timeout_is_scoped_and_does_not_store_exception(
    identity_probe_db, monkeypatch
):
    _, factory, _ = identity_probe_db
    monkeypatch.setattr(health_runtime, "get_session_factory", lambda: factory)
    async with factory.begin() as db:
        db.add(
            IndexerConfig(
                id=12,
                name="Manual",
                indexer_type=IndexerType.NEWZNAB,
                url="https://offline.invalid",
                api_key="",
                enabled=True,
            )
        )
    probe = AsyncMock(side_effect=TimeoutError("private exception data"))
    monkeypatch.setattr(HealthService, "_check_indexer_subject", probe)
    result = await health_runtime.run_subject_refresh("indexers", "12")
    assert result.status == HealthStatus.UNHEALTHY
    assert result.message == "Check timed out"
    async with factory() as db:
        rows = (await db.scalars(select(HealthCurrentStatus))).all()
        assert {r.subject_key for r in rows} == {None, "12"}
        assert all("private exception data" not in str(r.details_json) for r in rows)
