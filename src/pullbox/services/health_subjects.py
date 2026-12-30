"""Recheck one configured route without replaying its peers' observations."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import func, select

from pullbox.models.client import DownloadClientConfig
from pullbox.models.config import SystemConfig
from pullbox.models.health import HealthCurrentStatus, HealthStatus
from pullbox.models.indexer import IndexerConfig
from pullbox.providers.base import ProviderRegistry
from pullbox.services.health_download_client_checks import _check_direct_download_subjects
from pullbox.services.health_helpers import (
    _serialize_download_client_summary,
    _serialize_indexer_summary,
)
from pullbox.services.health_signals import Signal, parse_health_details
from pullbox.services.health_types import CheckOutcome

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger(__name__)
_MANAGERS = ("prowlarr", "jackett")


async def _targets(db: AsyncSession, component: str) -> dict[str, str]:
    """Use actual enabled targets, not a list supplied by the browser."""
    if component == "download_clients":
        clients = await db.execute(
            select(DownloadClientConfig.id, DownloadClientConfig.name).where(
                DownloadClientConfig.enabled.is_(True)
            )
        )
        return {str(key): name for key, name in clients}
    if component != "indexers":
        return {}
    keys = [f"{m}_{key}" for m in _MANAGERS for key in ("url", "api_key")]
    configured = set(
        await db.scalars(
            select(SystemConfig.key).where(
                SystemConfig.key.in_(keys), func.trim(SystemConfig.value) != ""
            )
        )
    )
    targets = {m: m.title() for m in _MANAGERS if {f"{m}_url", f"{m}_api_key"} <= configured}
    indexers = await db.execute(
        select(IndexerConfig.id, IndexerConfig.name).where(
            IndexerConfig.enabled.is_(True), IndexerConfig.manager_available.is_(True)
        )
    )
    targets.update({str(key): name for key, name in indexers})
    return targets


async def _manager_block(db: AsyncSession, indexer: IndexerConfig) -> CheckOutcome | None:
    """Honor a known manager outage without probing the manager or its other indexers."""
    from pullbox.services.health_indexer_checks import _skipped_indexer_subject

    manager = str(indexer.source)
    if manager not in _MANAGERS:
        return None
    rows = list(
        await db.scalars(
            select(HealthCurrentStatus).where(
                HealthCurrentStatus.component == "indexers",
                HealthCurrentStatus.subject_key_norm == manager,
            )
        )
    )
    summary = next((r for r in rows if r.is_summary), None)
    if not summary or summary.status == HealthStatus.HEALTHY:
        return None
    working = {r.check_name for r in rows if r.status == HealthStatus.HEALTHY}
    if {"authentication", "api_connectivity"} <= working:
        return None
    manager_outcome = CheckOutcome(
        "indexers", summary.check_name, summary.status, summary.message or "Manager unavailable"
    )
    skipped = _skipped_indexer_subject(indexer, manager_outcome, manager_name=manager.title())
    skipped.details.update(Signal.UNCHECKED.details())
    return skipped


async def _probe(db: AsyncSession, component: str, key: str) -> CheckOutcome | None:
    from pullbox.composition.providers import register_download_clients
    from pullbox.services.direct_resolver_service import build_manual_torznab_resolver_options
    from pullbox.services.health_service import HealthService

    if component == "download_clients":
        registry = ProviderRegistry()
        errors = await register_download_clients(db, registry, config_id=int(key))
        service = HealthService(registry=registry, bootstrap_errors={"download_clients": errors})
        outcomes = await service._check_download_clients(db, config_id=int(key))
        return next((o for o in outcomes if o.subject_key == key), None)
    service = HealthService()
    if key in _MANAGERS:
        load, check = (
            (service._load_prowlarr_subject_config, service._check_prowlarr_subject)
            if key == "prowlarr"
            else (service._load_jackett_subject_config, service._check_jackett_subject)
        )
        url, token = await load(db)
        if not url or not token:
            return None
        return await check(url=url, api_key=token)
    indexer = await db.get(IndexerConfig, int(key))
    if not indexer or not indexer.enabled or not indexer.manager_available:
        return None
    if skipped := await _manager_block(db, indexer):
        return skipped
    options = await build_manual_torznab_resolver_options(db, indexer)
    return await service._check_indexer_subject(indexer, options)


async def _aggregate(
    db: AsyncSession, targets: dict[str, str], result: CheckOutcome
) -> CheckOutcome:
    """Recompute the component from current records. Only the target was measured."""
    component = result.component
    saved = {
        row.subject_key: row
        for row in await db.scalars(
            select(HealthCurrentStatus).where(
                HealthCurrentStatus.component == component,
                HealthCurrentStatus.is_summary.is_(True),
                HealthCurrentStatus.subject_key.is_not(None),
            )
        )
    }
    peers: list[CheckOutcome] = []
    for key, name in targets.items():
        if key == result.subject_key:
            peers.append(result)
            continue
        row = saved.get(key)
        item = CheckOutcome(
            component,
            row.check_name if row else "summary",
            row.status if row else HealthStatus.UNKNOWN,
            (row.message or "") if row else "Not checked",
            subject_key=key,
            subject_label=name,
            response_time_ms=(row.response_time_ms or 0.0) if row else 0.0,
            details=(parse_health_details(row.details_json) or {})
            if row
            else Signal.UNCHECKED.details(),
        )
        if component == "indexers":
            item.details.setdefault("subject_kind", "proxy" if key in _MANAGERS else "indexer")
        peers.append(item)
    if component == "download_clients":
        peers.extend(await _check_direct_download_subjects(db))
    serialize = (
        _serialize_indexer_summary
        if component == "indexers"
        else _serialize_download_client_summary
    )
    details: dict[str, Any] = {
        "checks": [serialize(p) for p in peers],
        "rechecked_subject": result.subject_key,
    }
    if component == "indexers":
        count = sum(k in _MANAGERS for k in targets)
        details.update(proxy_count=count, indexer_count=len(targets) - count)
    issues = [p for p in peers if p.status in {HealthStatus.DEGRADED, HealthStatus.UNHEALTHY}]
    healthy = sum(p.status == HealthStatus.HEALTHY for p in peers)
    if issues:
        status = (
            HealthStatus.UNHEALTHY
            if all(p.status == HealthStatus.UNHEALTHY for p in peers)
            else HealthStatus.DEGRADED
        )
        message = f"{len(issues)} of {len(peers)} services need attention."
    elif healthy < len(peers):
        status = HealthStatus.UNKNOWN
        waiting = any(p.details.get("state") == Signal.WAITING for p in peers)
        details.update((Signal.WAITING if waiting else Signal.UNCHECKED).details())
        message = f"{healthy} of {len(peers)} services verified."
    else:
        status = HealthStatus.HEALTHY
        message = "All services available."
    return CheckOutcome(
        component,
        "connectivity",
        status,
        message,
        details=details,
        response_time_ms=result.response_time_ms,
    )


async def refresh_subject(db: AsyncSession, component: str, key: str) -> CheckOutcome | None:
    from pullbox.services.health_persistence import persist_health_outcomes
    from pullbox.services.health_service import _CHECK_TIMEOUT_SECONDS

    targets = await _targets(db, component)
    if key not in targets:
        return None
    try:
        result = await asyncio.wait_for(_probe(db, component, key), timeout=_CHECK_TIMEOUT_SECONDS)
    except Exception as exc:
        await db.rollback()
        logger.warning(
            "health_subject_failed",
            component=component,
            subject_key=key,
            error_type=type(exc).__name__,
        )
        result = CheckOutcome(
            component,
            "proxy_summary"
            if key in _MANAGERS
            else ("indexer_summary" if component == "indexers" else "client_summary"),
            HealthStatus.UNHEALTHY,
            "Check timed out" if isinstance(exc, TimeoutError) else "Connection check failed",
            subject_key=key,
            subject_label=targets[key],
            actionable_guidance="Check the saved address and credentials in Settings.",
        )
    if not result or result.component != component or result.subject_key != key:
        return None
    if component == "indexers":
        result.details.setdefault("subject_kind", "proxy" if key in _MANAGERS else "indexer")
    summary = await _aggregate(db, targets, result)
    await persist_health_outcomes(db, [summary, result], only_subject=key)
    return result
