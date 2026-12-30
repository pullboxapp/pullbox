"""ComicVine-specific health check implementation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pullbox.models.health import HealthStatus
from pullbox.services.health_helpers import (
    _STATUS_PRECEDENCE,
    _serialize_sub_check,
    health_duration,
    provider_latency,
)
from pullbox.services.health_signals import Signal
from pullbox.services.health_types import CheckOutcome, SubCheckOutcome

if TYPE_CHECKING:
    from pullbox.providers.base import ProviderRegistry


async def check_comicvine(registry: ProviderRegistry | None) -> CheckOutcome:
    """Verify ComicVine auth, connectivity, latency, and rate-limit state."""
    if not registry or not registry.has_metadata_provider("comicvine"):
        return CheckOutcome(
            component="comicvine",
            check_name="api_connectivity",
            status=HealthStatus.UNKNOWN,
            message="Not configured",
            details=Signal.DISABLED.details(),
            actionable_guidance=(
                "Configure the API key in Settings > Metadata, or set "
                "the PULLBOX_COMICVINE_API_KEY environment variable."
            ),
        )

    provider = registry.get_metadata_provider("comicvine")
    health = await provider.test_connection()
    provider_details = dict(health.details or {})
    status_code = str(provider_details.get("status_code") or "").strip()
    invalid_key = status_code in {"100", "401", "403"}
    if status_code in {"107", "420", "429"}:
        check = SubCheckOutcome(
            "rate_limit",
            "Rate limit",
            HealthStatus.UNKNOWN,
            "Waiting for the Comic Vine request limit to reset.",
            details=Signal.WAITING.details(),
        )
        return CheckOutcome(
            "comicvine",
            "api_connectivity",
            HealthStatus.UNKNOWN,
            "Rate limit reached",
            details={
                **Signal.WAITING.details(),
                "status_code": status_code,
                "checks": [_serialize_sub_check(check)],
            },
            sub_checks=(check,),
        )
    network_failure = not health.healthy and not invalid_key

    sub_checks: list[SubCheckOutcome] = [
        SubCheckOutcome(
            check_name="api_key",
            name="API key",
            status=HealthStatus.UNHEALTHY if invalid_key else HealthStatus.HEALTHY,
            message="Invalid API key" if invalid_key else "Configured",
            details={"status_code": status_code} if status_code else {},
        ),
        SubCheckOutcome(
            check_name="api_connectivity",
            name="API connectivity",
            status=HealthStatus.UNHEALTHY if network_failure else HealthStatus.HEALTHY,
            message=health.message if network_failure else "Reachable",
            details={"status_code": status_code} if status_code else {},
        ),
        SubCheckOutcome(
            check_name="api_latency",
            name="API latency",
            status=(
                HealthStatus.UNKNOWN
                if network_failure
                else provider_latency(health.response_time_ms)
            ),
            message=(
                "Not measured"
                if network_failure
                else health_duration(float(health.response_time_ms or 0.0))
            ),
            response_time_ms=health.response_time_ms if not network_failure else None,
        ),
        SubCheckOutcome(
            check_name="rate_limit",
            name="Rate limit",
            status=(HealthStatus.UNKNOWN if network_failure else HealthStatus.HEALTHY),
            message=("Not evaluated" if network_failure else "No rate limit detected"),
            details={"status_code": status_code} if status_code else {},
        ),
    ]

    worst = max(
        (check.status for check in sub_checks),
        key=lambda status: _STATUS_PRECEDENCE.get(status, 0),
        default=HealthStatus.UNKNOWN,
    )

    if invalid_key:
        message = "API key invalid"
        guidance = "ComicVine rejected the configured API key. Update it in Settings > Metadata."
    elif network_failure:
        message = "API unreachable"
        guidance = (
            "ComicVine API is unreachable. Check network connectivity and that "
            "api.comicvine.com is accessible."
        )
    elif any(
        check.check_name == "api_latency" and check.status != HealthStatus.HEALTHY
        for check in sub_checks
    ):
        message = "API latency elevated"
        guidance = (
            "ComicVine is reachable but responding slowly. Metadata lookups may feel delayed."
        )
    else:
        message = "API connected"
        guidance = ""

    return CheckOutcome(
        component="comicvine",
        check_name="api_connectivity",
        status=worst,
        message=message,
        details={
            "checks": [_serialize_sub_check(check) for check in sub_checks],
            **provider_details,
            **(
                Signal.ATTENTION
                if invalid_key
                else Signal.UNAVAILABLE
                if network_failure
                else Signal(worst.value)
            ).details(),
        },
        response_time_ms=health.response_time_ms,
        actionable_guidance=guidance,
        sub_checks=tuple(sub_checks),
    )
