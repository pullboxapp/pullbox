"""Local metadata diagnostics. Never construct a provider or reserve a request."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from pydantic import ValidationError
from sqlalchemy import String, select

from pullbox.config import get_settings
from pullbox.core.metadata_identity import MetadataSource
from pullbox.core.metadata_proxy import locg_enabled
from pullbox.models.health import HealthCurrentStatus, HealthStatus
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.providers.metadata.gcd_local_database import verifying_mount
from pullbox.schemas.metadata_sources import SourceStatus
from pullbox.services.catalog.reader import get_catalog_reader
from pullbox.services.gcd_local_activation import _bounded_mounted_state, active_snapshot
from pullbox.services.health_helpers import _serialize_sub_check, provider_latency
from pullbox.services.health_signals import Signal, parse_health_details, recent
from pullbox.services.health_types import CheckOutcome, SubCheckOutcome
from pullbox.services.locg_budget import (
    BACKGROUND_LIMIT,
    HOURLY_LIMIT,
    ArtworkLedger,
    Budget,
    LocgLedger,
)
from pullbox.services.metadata_cache_policy import READ_KIND
from pullbox.services.metadata_source_status import source_status

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.config import PullboxSettings
    from pullbox.core.provider_timing import LatencySample
    from pullbox.schemas.metadata_sources import SourceDescriptor

SOURCE_LABELS = {
    "comicvine_local": "Comic Vine Local",
    "comicvine_api": "Comic Vine API",
    "metron_api": "Metron",
    "gcd_local": "GCD Local",
    "gcd_api_v2": "GCD API",
    "locg": "LOCG metadata",
    "locg_artwork": "LOCG artwork",
}


def _check(
    key: str,
    state: Signal,
    message: str,
    observed: datetime | None = None,
    resume: datetime | None = None,
) -> SubCheckOutcome:
    if observed:
        message += f" Last observation: {observed.astimezone(UTC):%b %d, %Y %H:%M UTC}."
    if resume:
        message += f" Retry after {resume.astimezone(UTC):%b %d, %Y %H:%M:%S UTC}."
    return SubCheckOutcome(
        key, SOURCE_LABELS[key], state.severity, message, details=state.details(observed, resume)
    )


async def _online(
    session: AsyncSession,
    item: SourceDescriptor,
    now: datetime,
    *,
    window: timedelta = timedelta(days=1),
) -> SubCheckOutcome:
    key = item.source.value
    account = item.account
    observed = item.last_tested_at
    if account and account.status == SourceStatus.AUTHENTICATION_FAILED:
        return _check(
            key,
            Signal.ATTENTION,
            "Authentication blocked. Check credentials in Settings > Metadata.",
        )
    deadlines = (
        [d for d in (account.retry_at, account.probe_until) if d and d > now] if account else []
    )
    quota = []
    if item.quota:
        for label, quota_window in (
            ("Short window", item.quota.burst),
            ("Daily", item.quota.daily),
        ):
            if quota_window and quota_window.reset_at > now:
                quota.append(f"{label}: {quota_window.remaining} of {quota_window.limit} left.")
                if not quota_window.remaining:
                    deadlines.append(quota_window.reset_at)
    if item.deferred_work:
        quota.append(f"Deferred lookups: {item.deferred_work}.")
    extra = "".join(f" {part}" for part in quota)
    if deadlines:
        return _check(
            key, Signal.WAITING, "Requests temporarily deferred." + extra, resume=max(deadlines)
        )
    if item.cache_revision:
        # Only an upstream response for this configuration is evidence. Never
        # use cache last-access times, which advance on offline reads.
        fetched = await session.scalar(
            select(Entry.fetched_at)
            .where(
                Entry.provider_name == key,
                Entry.cache_kind == READ_KIND,
                Entry.fetched_at >= now - window,
                Entry.fetched_at <= now,
                Entry.request["source"].as_string() == key,
                Entry.request["revision"].as_string().cast(String) == str(item.cache_revision),
                Entry.payload["status"].as_string().in_(("ok", "empty")),
            )
            .order_by(Entry.fetched_at.desc())
            .limit(1)
        )
        if fetched and (not observed or fetched > observed):
            return _check(key, Signal.HEALTHY, "Last lookup succeeded." + extra, fetched)
    if not observed or not now - window < observed <= now:
        return _check(
            key,
            Signal.UNCHECKED,
            f"No test in the last {window // timedelta(hours=1)} hours." + extra,
            observed,
        )
    if item.last_status in {SourceStatus.OK, SourceStatus.EMPTY, SourceStatus.NOT_MODIFIED}:
        return _check(key, Signal.HEALTHY, "Last test succeeded." + extra, observed)
    if item.last_status == SourceStatus.AUTHENTICATION_FAILED:
        return _check(
            key,
            Signal.ATTENTION,
            "Authentication failed. Check Settings > Metadata." + extra,
            observed,
        )
    if item.last_status in {
        SourceStatus.TIMEOUT,
        SourceStatus.UNAVAILABLE,
        SourceStatus.INCOMPATIBLE_RESPONSE,
    }:
        return _check(
            key,
            Signal.UNAVAILABLE,
            "Last test: " + item.last_status.value.replace("_", " ") + "." + extra,
            observed,
        )
    return _check(key, Signal.UNCHECKED, "No current test result." + extra, observed)


async def source_health(
    session: AsyncSession,
    item: SourceDescriptor,
    now: datetime,
    *,
    window: timedelta = timedelta(days=1),
) -> SubCheckOutcome:
    key = item.source.value
    if not item.enabled or item.availability in {
        SourceStatus.DISABLED,
        SourceStatus.FEATURE_DISABLED,
    }:
        return _check(key, Signal.DISABLED, "Source disabled.")
    if item.availability is not None:
        return _check(key, Signal.ATTENTION, "Check source configuration in Settings > Metadata.")
    if item.source is MetadataSource.COMICVINE_LOCAL:
        try:
            async with asyncio.timeout(2):
                version = await get_catalog_reader().mounted_version()
        except (TimeoutError, ValueError, KeyError, OSError):
            version = None
        if version:
            return _check(key, Signal.HEALTHY, f"Active catalog {version} is present.", now)
        return _check(
            key, Signal.UNAVAILABLE, "Active catalog not available. Check Settings > Metadata.", now
        )
    if item.source is MetadataSource.GCD_LOCAL:
        try:
            snapshot = await active_snapshot(session)
        except ValidationError:
            snapshot = None
        if not snapshot or snapshot.path != item.settings.database_path:
            return _check(
                key, Signal.ATTENTION, "Validate the selected catalog in Settings > Metadata.", now
            )
        state = await _bounded_mounted_state(snapshot)
        if state == "matches":
            return _check(key, Signal.HEALTHY, "Mounted catalog matches the validated file.", now)
        if state == "unavailable" and verifying_mount(snapshot):
            return _check(key, Signal.WAITING, "Verifying the remounted GCD catalog.", now)
        return _check(
            key,
            Signal.UNAVAILABLE,
            f"Catalog {state}. Check the mount and validate in Settings > Metadata.",
            now,
        )
    return await _online(session, item, now, window=window)


async def comicvine_gate(session: AsyncSession) -> tuple[CheckOutcome | None, int | None]:
    """Return any hold and the configuration revision checked for this request."""
    items = await source_status(session, gcd_api_enabled=get_settings().metadata_gcd_api_v2_enabled)
    for item in items:
        if item.source is not MetadataSource.COMICVINE_API:
            continue
        now = datetime.now(UTC)
        account = item.account
        held = account and (
            account.status == SourceStatus.AUTHENTICATION_FAILED
            or any(stamp and stamp > now for stamp in (account.retry_at, account.probe_until))
        )
        if item.enabled and not held and item.availability in (None, SourceStatus.UNCONFIGURED):
            return None, item.cache_revision
        check = await source_health(session, item, now)
        return comicvine_observation(check), None
    return None, None


def comicvine_observation(check: SubCheckOutcome) -> CheckOutcome:
    return CheckOutcome(
        "comicvine",
        "api_connectivity",
        check.status,
        check.message,
        details={**check.details, "checks": [_serialize_sub_check(check)]},
        sub_checks=(check,),
    )


async def _locg(session: AsyncSession, enabled: bool, now: datetime) -> list[SubCheckOutcome]:
    lanes = (("locg", LocgLedger), ("locg_artwork", ArtworkLedger))
    if not enabled:
        return [_check(key, Signal.DISABLED, "LOCG disabled.") for key, _ in lanes]
    rows = await session.execute(
        select(Entry.cache_kind, Entry.payload).where(
            Entry.provider_name == "locg",
            Entry.cache_key == "shared",
            Entry.cache_kind.in_([ledger.kind for _, ledger in lanes]),
        )
    )
    saved = {kind: payload for kind, payload in rows}
    checks = []
    for key, ledger in lanes:
        try:
            usage = ledger.model.model_validate(saved.get(ledger.kind, ledger.initial))
        except ValidationError:
            checks.append(
                _check(
                    key, Signal.ATTENTION, "Request history unavailable. Check Settings > Metadata."
                )
            )
            continue
        usage.trim(now)
        observed = usage.last_attempt
        resume = usage.paused_until
        quota = ""
        if isinstance(usage, Budget):
            quota = f" {usage.used} of {HOURLY_LIMIT} requests used this hour."
            background = usage.quota_deadline(BACKGROUND_LIMIT)
            if background:
                resume = max(background, resume or background)
                quota += " Background quota reached."
        if usage.hold:
            checks.append(
                _check(
                    key,
                    Signal.ATTENTION,
                    "Access paused. Review Settings > Metadata." + quota,
                    observed,
                )
            )
        elif resume:
            checks.append(
                _check(key, Signal.WAITING, "Automatic cooldown." + quota, observed, resume)
            )
        elif recent(observed, now) and usage.last_status and usage.last_status >= 500:
            checks.append(
                _check(
                    key,
                    Signal.UNAVAILABLE,
                    f"Last request failed: HTTP {usage.last_status}." + quota,
                    observed,
                )
            )
        elif (
            usage.last_success
            and recent(usage.last_success, now)
            and (not observed or usage.last_success >= observed)
        ):
            checks.append(
                _check(key, Signal.HEALTHY, "Last request succeeded." + quota, usage.last_success)
            )
        else:
            message = "No successful request in the last 24 hours."
            if recent(observed, now):
                message = (
                    f"Last request: HTTP {usage.last_status}."
                    if usage.last_status
                    else "No confirmed response."
                )
            checks.append(_check(key, Signal.UNCHECKED, message + quota, observed))
    return checks


async def _apply_timings(
    session: AsyncSession, checks: list[SubCheckOutcome], sample: LatencySample | None
) -> None:
    """Only reuse the timing of the exact same successful observation."""
    previous = {
        row.check_name: row
        for row in await session.scalars(
            select(HealthCurrentStatus).where(
                HealthCurrentStatus.component == "metadata",
                HealthCurrentStatus.is_summary.is_(False),
                HealthCurrentStatus.subject_key_norm == "",
                HealthCurrentStatus.response_time_ms.is_not(None),
            )
        )
    }
    for i, check in enumerate(checks):
        observed = check.details.get("observed_at")
        if not observed or check.status != HealthStatus.HEALTHY:
            continue
        saved = previous.get(check.check_name)
        live = sample is not None and sample.source == check.check_name
        if sample is not None and live and sample.observed_at.isoformat() == observed:
            elapsed = sample.response_time_ms
        elif (
            saved
            and saved.response_time_ms is not None
            and (parse_health_details(saved.details_json) or {}).get("observed_at") == observed
        ):
            elapsed = saved.response_time_ms
            live = False
        else:
            continue
        grade = provider_latency(elapsed)
        checks[i] = replace(
            check,
            status=grade,
            response_time_ms=elapsed,
            details={**check.details, "state": grade.value, "timing_reused": not live},
        )


async def check_metadata(
    session: AsyncSession,
    settings: PullboxSettings | None = None,
    *,
    sample: LatencySample | None = None,
) -> CheckOutcome:
    settings = settings or get_settings()
    items = await source_status(session, gcd_api_enabled=settings.metadata_gcd_api_v2_enabled)
    now = datetime.now(UTC)
    checks = [
        await source_health(session, item, now)
        for item in items
        if item.source is not MetadataSource.COMICVINE_API
    ]
    checks.extend(
        await _locg(session, settings.metadata_locg_experimental_enabled and locg_enabled(), now)
    )
    await _apply_timings(session, checks, sample)
    slow = [
        check.name
        for check in checks
        if check.details["state"] in {Signal.DEGRADED, Signal.UNHEALTHY}
    ]
    flagged = [
        check.name
        for check in checks
        if check.details["state"] in {Signal.ATTENTION, Signal.UNAVAILABLE}
    ]
    states = {check.details["state"] for check in checks}
    if flagged or slow:
        state = (
            Signal.UNHEALTHY
            if Signal.UNHEALTHY in states
            else Signal.ATTENTION
            if flagged
            else Signal.DEGRADED
        )
        message = "Review: " + ", ".join(flagged) + "." if flagged else ""
        if slow:
            message = (message + " Reachable but slow: " + ", ".join(slow) + ".").strip()
    elif Signal.WAITING in states:
        state = Signal.WAITING
        message = "Waiting for request limits to reset."
    elif Signal.UNCHECKED in states:
        state = Signal.UNCHECKED
        message = "Some sources have no recent test."
    elif Signal.HEALTHY in states:
        state = Signal.HEALTHY
        message = "Enabled sources available."
    else:
        state = Signal.DISABLED
        message = "No enabled sources."
    return CheckOutcome(
        "metadata",
        "sources",
        state.severity,
        message,
        details={**state.details(), "checks": [_serialize_sub_check(check) for check in checks]},
        sub_checks=tuple(checks),
        actionable_guidance="Review flagged sources in Settings > Metadata." if flagged else "",
    )
