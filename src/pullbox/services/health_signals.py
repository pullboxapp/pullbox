"""Operator-facing health states, independent of the four stored severities."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from pullbox.models.direct_acquisition import (
    DirectHostConfig,
    DirectHostOperationalResult,
    DirectProviderConfig,
)
from pullbox.models.health import HealthCurrentStatus, HealthStatus
from pullbox.schemas.health import HealthComponentDetail

if TYPE_CHECKING:
    from collections.abc import Iterable

    from pullbox.services.direct_host_settings import DirectHostSettingRead
    from pullbox.services.direct_provider_registration import DirectProviderRecord

HEALTH_COMPONENT_ORDER = (
    "database",
    "filesystem",
    "comicvine",
    "metadata",
    "download_clients",
    "indexers",
    "scheduler",
    "system",
)


def parse_health_details(details_json: str | None) -> dict[str, Any] | None:
    if not details_json:
        return None
    try:
        parsed = json.loads(details_json)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def current_summary(row: HealthCurrentStatus) -> HealthComponentDetail:
    """Project a current observation without changing the saved run or its history."""
    details = parse_health_details(row.details_json)
    status, message = row.status, row.message
    checks = details.get("checks") if details else None
    if row.component == "download_clients" and details and isinstance(checks, list):
        now = datetime.now(UTC)
        stale = False
        for check in checks:
            if (
                not isinstance(check, dict)
                or check.get("client_type") not in ("direct_provider", "artifact_host")
                or check.get("status") != "healthy"
            ):
                continue
            try:
                observed = datetime.fromisoformat(str(check.get("observed_at")))
            except ValueError:
                observed = None
            if observed and observed.tzinfo and recent(observed, now):
                continue
            stale = True
            check.update(
                status=HealthStatus.UNKNOWN.value,
                state=Signal.UNCHECKED.value,
                message="No verified observation in the last 24 hours.",
            )
        if stale and status == HealthStatus.HEALTHY:
            status = HealthStatus.UNKNOWN
            details.update(Signal.UNCHECKED.details())
            verified = sum(isinstance(c, dict) and c.get("status") == "healthy" for c in checks)
            message = (
                f"{verified} of {len(checks)} acquisition routes verified. "
                f"{len(checks) - verified} not checked."
            )
    return HealthComponentDetail(
        component=row.component,
        status=status,
        message=message,
        details=details,
        response_time_ms=round(float(row.response_time_ms or 0.0), 1),
        last_checked=row.checked_at,
    )


def overall_status(rows: Iterable[HealthComponentDetail]) -> HealthStatus:
    """Ignore explicitly neutral monitors, not unexplained missing results."""
    states = {
        row.status for row in rows if row.status != HealthStatus.UNKNOWN or not neutral(row.details)
    }
    for state in (
        HealthStatus.UNHEALTHY,
        HealthStatus.DEGRADED,
        HealthStatus.UNKNOWN,
        HealthStatus.HEALTHY,
    ):
        if state in states:
            return state
    return HealthStatus.UNKNOWN


class Signal(StrEnum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"
    ATTENTION = "needs_attention"
    UNAVAILABLE = "unavailable"
    WAITING = "waiting"
    UNCHECKED = "not_checked"
    DISABLED = "disabled"

    @property
    def severity(self) -> HealthStatus:
        return {
            Signal.HEALTHY: HealthStatus.HEALTHY,
            Signal.DEGRADED: HealthStatus.DEGRADED,
            Signal.UNHEALTHY: HealthStatus.UNHEALTHY,
            Signal.ATTENTION: HealthStatus.DEGRADED,
            Signal.UNAVAILABLE: HealthStatus.UNHEALTHY,
        }.get(self, HealthStatus.UNKNOWN)

    def details(
        self, observed: datetime | None = None, resume: datetime | None = None
    ) -> dict[str, str]:
        values: dict[str, str] = {"state": self.value}
        if observed:
            values["observed_at"] = observed.astimezone(UTC).isoformat()
        if resume:
            values["resume_at"] = resume.astimezone(UTC).isoformat()
        return values


def recent(observed: datetime | None, now: datetime) -> bool:
    return observed is not None and now - timedelta(days=1) <= observed <= now


def direct_signal(
    config: DirectProviderConfig | DirectHostConfig | DirectProviderRecord | DirectHostSettingRead,
    now: datetime,
) -> tuple[Signal, datetime | None]:
    """Only successful operations or explicit checks can attest to reachability."""
    from pullbox.services.direct_provider_registration import DirectProviderRecord

    resume = None
    times: tuple[datetime | None, ...]
    if isinstance(config, (DirectProviderConfig, DirectProviderRecord)):
        state = config.state.value
        times = (config.last_tested_at, config.last_health_at)
    else:
        state = config.reachability_state.value
        times = (
            config.last_tested_at
            if isinstance(config, DirectHostConfig)
            else config.last_checked_at,
            config.last_reachable_at,
            config.last_operational_at
            if config.last_operational_result == DirectHostOperationalResult.SUCCESSFUL
            else None,
        )
        resume = config.quota_reset_at
    observed = max((stamp for stamp in times if stamp), default=None)
    if state == "disabled":
        return Signal.DISABLED, observed
    if state == "authentication_required":
        return Signal.ATTENTION, observed
    if state in {"rate_limited", "quota_limited"}:
        active = resume > now if resume else recent(observed, now)
        return (Signal.WAITING if active else Signal.UNCHECKED), observed
    if not recent(observed, now):
        return Signal.UNCHECKED, observed
    return {
        "healthy": Signal.HEALTHY,
        "reachable": Signal.HEALTHY,
        "degraded": Signal.ATTENTION,
        "incompatible": Signal.ATTENTION,
        "unavailable": Signal.UNAVAILABLE,
        "not_reachable": Signal.UNAVAILABLE,
    }.get(state, Signal.UNCHECKED), observed


def neutral(details: object) -> bool:
    return isinstance(details, dict) and details.get("state") in (
        Signal.DISABLED,
        Signal.WAITING,
        Signal.UNCHECKED,
    )


def signal_label(details: object, fallback: str) -> str:
    state = details.get("state") if isinstance(details, dict) else None
    if isinstance(state, str) and state in Signal:
        return state.replace("_", " ").capitalize()
    return fallback.capitalize()
