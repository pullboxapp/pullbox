"""Project stored observations without probing, refreshing or returning operator data."""

import re
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError, ValidationError
from pullbox.models.direct_acquisition import DirectArtifactHostKind
from pullbox.models.health import (
    HealthCheckResult,
    HealthCurrentStatus,
    HealthIncident,
    HealthStatus,
)
from pullbox.schemas.api_system import HealthOverview, Incident, Observation
from pullbox.schemas.health import HealthComponentDetail
from pullbox.services.health_metadata import SOURCE_LABELS
from pullbox.services.health_signals import (
    HEALTH_COMPONENT_ORDER,
    Signal,
    current_summary,
    overall_status,
    parse_health_details,
)

# Some check names are generated from operator-defined paths and display names.
_CHECKS = {
    "accessibility",
    "api_compatibility",
    "api_connectivity",
    "api_key",
    "api_latency",
    "artifact_host_reachability",
    "artifact_host_summary",
    "authentication",
    "capabilities",
    "client_identity",
    "client_summary",
    "connection_round_trip",
    "connectivity",
    "cpu_load",
    "database_bloat",
    "database_size",
    "direct_provider_summary",
    "disk_pressure",
    "endpoint_reachability",
    "exclusive_task_blocks",
    "failed_tasks",
    "indexer_registry",
    "indexer_summary",
    "integrity_check",
    "latency",
    "memory_pressure",
    "missed_executions",
    "overdue_tasks",
    "overlap_skips",
    "permissions",
    "provider_protocol",
    "proxy_summary",
    "query_latency",
    "queue_access",
    "rate_limit",
    "resources",
    "scheduler_runtime",
    "search_cooldown",
    "socket",
    "sources",
    "status",
    "stuck_tasks",
    "swap_pressure",
    *SOURCE_LABELS,
}


def require_component(component: str, subject_key: str | None = None) -> None:
    if component not in HEALTH_COMPONENT_ORDER:
        raise NotFoundError("HealthComponent", component)
    if subject_key is not None and _subject(component, subject_key) is None:
        raise ValidationError("Use a subject key returned for this Health component.")


def _subject(component: str, key: str | None) -> str | None:
    if not key:
        return None
    if component == "indexers" and key in ("prowlarr", "jackett"):
        return key
    if component == "download_clients":
        if (
            key.startswith("artifact-host:")
            and key.removeprefix("artifact-host:") in DirectArtifactHostKind
        ):
            return key
        if re.fullmatch(r"direct-provider:[1-9][0-9]{0,18}", key):
            return key
    if component in ("indexers", "download_clients") and re.fullmatch(r"[1-9][0-9]{0,18}", key):
        return key
    return None


def _time(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def observation(
    row: HealthCurrentStatus | HealthCheckResult,
    summary: HealthComponentDetail | None = None,
) -> Observation:
    if isinstance(row, HealthCurrentStatus) and row.is_summary:
        summary = summary or current_summary(row)
        status, details = summary.status, summary.details
    else:
        status, details = row.status, parse_health_details(row.details_json)
    details = details or {}
    state = details.get("state")
    return Observation(
        id=row.id,
        component=row.component,
        check=row.check_name if row.check_name in _CHECKS else None,
        subject_key=_subject(row.component, row.subject_key),
        is_summary=row.is_summary,
        status=status,
        signal=Signal(state) if isinstance(state, str) and state in Signal else None,
        checked_at=row.checked_at,
        response_time_ms=row.response_time_ms,
        observed_at=_time(details.get("observed_at")),
        resume_at=_time(details.get("resume_at")),
    )


def incident(row: HealthIncident) -> Incident:
    return Incident(
        id=row.id,
        component=row.component,
        check=row.check_name if row.check_name in _CHECKS else None,
        subject_key=_subject(row.component, row.subject_key),
        is_summary=row.is_summary,
        status=row.status,
        first_seen_at=row.first_seen_at,
        last_seen_at=row.last_seen_at,
        resolved_at=row.resolved_at,
        occurrence_count=row.occurrence_count,
        last_response_time_ms=row.last_response_time_ms,
    )


async def overview(db: AsyncSession) -> HealthOverview:
    rows = await db.scalars(
        select(HealthCurrentStatus).where(
            HealthCurrentStatus.component.in_(HEALTH_COMPONENT_ORDER),
            HealthCurrentStatus.is_summary.is_(True),
            HealthCurrentStatus.subject_key_norm == "",
        )
    )
    ordered = sorted(rows, key=lambda row: HEALTH_COMPONENT_ORDER.index(row.component))
    summaries = [current_summary(row) for row in ordered]
    items = [observation(row, summary) for row, summary in zip(ordered, summaries, strict=True)]
    return HealthOverview(
        status=overall_status(summaries),
        last_checked=max((item.checked_at for item in items), default=None),
        components=items,
        summary={state: sum(item.status == state for item in items) for state in HealthStatus},
    )
