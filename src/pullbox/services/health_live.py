"""One bounded live observation, sharing the normal provider admission controls."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import structlog

from pullbox.config import get_settings
from pullbox.core.config_resolver import load_system_config_values
from pullbox.core.health_schedule import PROVIDERS, SCHEDULE_KEYS, hours_by_task
from pullbox.core.metadata_identity import MetadataSource
from pullbox.core.metadata_proxy import locg_enabled
from pullbox.core.metadata_scheduling import background_sync
from pullbox.core.provider_timing import LatencySample, measure
from pullbox.database import get_session_factory
from pullbox.models.health import HealthStatus
from pullbox.providers.metadata.locg import (
    CatalogPreviewError,
    LocgDeniedError,
    LocgPausedError,
    LocgProxyError,
)
from pullbox.schemas.metadata_sources import SourceStatus
from pullbox.services.health_helpers import health_duration, provider_latency
from pullbox.services.health_metadata import comicvine_observation, source_health
from pullbox.services.health_persistence import should_skip_comicvine_check
from pullbox.services.health_runtime import run_health_refresh
from pullbox.services.health_service import HealthService
from pullbox.services.health_signals import Signal
from pullbox.services.locg_budget import ArtworkDeferredError, Budget
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_source_status import source_status
from pullbox.services.metadata_sources import load_source_runtime, record_source_health

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from pullbox.config import PullboxSettings
    from pullbox.providers.metadata.locg import LocgDiscovery

logger = structlog.get_logger(__name__)
_locks = {key: asyncio.Lock() for key in PROVIDERS}
_REFERENCE_COVER = 1356696


@dataclass(frozen=True)
class ProbeResult:
    attempted: bool
    state: Signal
    message: str
    sample: LatencySample | None = None


_RECENT = ProbeResult(
    False, Signal.HEALTHY, "Recent successful request. No additional check needed."
)
_WAIT = ProbeResult(
    False, Signal.WAITING, "Check deferred by provider limits. See Settings > Metadata."
)
_SUCCESS = ProbeResult(True, Signal.HEALTHY, "Live check succeeded.")
_FAILED = ProbeResult(
    True, Signal.UNAVAILABLE, "Could not verify a response. See Settings > Metadata."
)


def _measured(sample: LatencySample | None) -> ProbeResult:
    if sample is None:
        return _SUCCESS
    state = Signal(provider_latency(sample.response_time_ms).value)
    duration = health_duration(sample.response_time_ms)
    label = PROVIDERS[sample.source][1]
    return ProbeResult(True, state, f"{label} reachable. Response time: {duration}.", sample)


async def _locg(key: str, reader: LocgDiscovery, window: timedelta, manual: bool) -> ProbeResult:
    store = reader.store
    if not store:
        return ProbeResult(False, Signal.ATTENTION, "Request history unavailable.")
    artwork = key == "locg_artwork"
    try:
        usage = await store.artwork.diagnostics() if artwork else await store.diagnostics()
        if usage.hold:
            return ProbeResult(False, Signal.ATTENTION, "Access paused. See Settings > Metadata.")
        if isinstance(usage, Budget):
            if usage.background_available:
                return _WAIT
        elif (
            usage.gate()
            or usage.active_until
            or usage.next_send
            or usage.exhausted(f"Cover:{_REFERENCE_COVER}")
        ):
            return _WAIT
        if (
            not manual
            and usage.last_success
            and usage.last_attempt
            and usage.last_success >= usage.last_attempt
            and store.now() - window < usage.last_attempt <= store.now()
        ):
            return _RECENT
        with measure(key) as timer:
            if artwork:
                if not await reader.library_cover(_REFERENCE_COVER):
                    return ProbeResult(
                        True, Signal.UNCHECKED, "Could not verify the reference cover."
                    )
            else:
                await reader.check_metadata()
        return _measured(timer.sample())
    except ArtworkDeferredError as exc:
        if exc.reason in {"cooldown", "artwork_403"}:
            return ProbeResult(True, Signal.WAITING, _WAIT.message)
        if exc.reason == "metadata":
            return ProbeResult(
                False, Signal.WAITING, "Artwork deferred while LOCG access is paused."
            )
        return ProbeResult(False, Signal.ATTENTION, "Check artwork access in Settings > Metadata.")
    except LocgPausedError as exc:
        return ProbeResult(exc.status is not None, Signal.WAITING, _WAIT.message)
    except LocgProxyError:
        return ProbeResult(
            False, Signal.ATTENTION, "Check the LOCG connection in Settings > Metadata."
        )
    except LocgDeniedError:
        return ProbeResult(True, Signal.ATTENTION, "Access paused. See Settings > Metadata.")
    except (CatalogPreviewError, TimeoutError, OSError):
        return _FAILED


async def probe(
    key: str,
    factory: async_sessionmaker[AsyncSession],
    settings: PullboxSettings,
    discovery: LocgDiscovery | None,
    *,
    manual: bool = False,
) -> ProbeResult:
    name = PROVIDERS[key][0]
    async with factory() as db:
        values = await load_system_config_values(db, SCHEDULE_KEYS)
    hours = hours_by_task(values, comicvine=settings.health_comicvine_interval_hours)
    # A few seconds of scheduler drift must not suppress every second check.
    window = timedelta(hours=hours[f"run_{name}_health_check"]) - timedelta(seconds=30)
    with background_sync():
        if key in {"locg", "locg_artwork"}:
            if not (settings.metadata_locg_experimental_enabled and locg_enabled() and discovery):
                return ProbeResult(False, Signal.DISABLED, "LOCG disabled.")
            return await _locg(key, discovery, window, manual)
        source = MetadataSource(key)
        gcd = settings.metadata_gcd_api_v2_enabled
        async with factory() as db:
            items = await source_status(db, gcd_api_enabled=gcd)
            item = next(i for i in items if i.source is source)
            now = datetime.now(UTC)
            unavailable = not item.enabled or item.availability is not None
            check = await source_health(db, item, now, window=window)
            state = Signal(check.details["state"])
            blocked = (
                unavailable
                or state == Signal.WAITING
                or (item.account and item.account.status == SourceStatus.AUTHENTICATION_FAILED)
            )
            if (
                source == MetadataSource.COMICVINE_API
                and not blocked
                and not manual
                and await should_skip_comicvine_check(
                    db, interval_minutes=window.total_seconds() / 60, revision=item.cache_revision
                )
            ):
                return _RECENT
            if blocked or (not manual and state == Signal.HEALTHY):
                if source == MetadataSource.COMICVINE_API:
                    await HealthService._persist_outcomes(db, [comicvine_observation(check)])
                    await db.commit()
                return ProbeResult(False, state, check.message) if blocked else _RECENT
            if source != MetadataSource.COMICVINE_API:
                runtime = await load_source_runtime(
                    db, gcd_api_enabled=gcd, sources=frozenset({source})
                )
                if runtime[0].policy.revision != item.revision or runtime[0].unavailable:
                    return ProbeResult(
                        False, Signal.UNCHECKED, "Provider settings changed. Check again."
                    )
        if source == MetadataSource.COMICVINE_API:
            # Keep the existing separate latency, authentication and quota history.
            outcomes = await run_health_refresh(component="comicvine")
            result = outcomes[0]
            if getattr(result, "response_time_ms", None) and result.details.get("state") in {
                Signal.HEALTHY,
                Signal.DEGRADED,
                Signal.UNHEALTHY,
            }:
                return _measured(LatencySample(key, now, result.response_time_ms))
            if result.status == HealthStatus.HEALTHY:
                return _SUCCESS
            return ProbeResult(
                True, Signal(result.details.get("state", Signal.ATTENTION)), result.message
            )
        with measure(key) as timer:
            result_api = await MetadataSourceRegistry(runtime, gcd_api_enabled=gcd).check(source)
        async with factory.begin() as db:
            if not await record_source_health(
                db, source, runtime[0].policy.revision, result_api, now
            ):
                return ProbeResult(
                    True, Signal.UNCHECKED, "Configuration changed. Result discarded."
                )
        if result_api.status in {SourceStatus.OK, SourceStatus.EMPTY, SourceStatus.NOT_MODIFIED}:
            return _measured(timer.sample(now))
        if result_api.status == SourceStatus.RATE_LIMITED:
            return ProbeResult(True, Signal.WAITING, _WAIT.message)
        return ProbeResult(
            True,
            Signal.ATTENTION,
            f"Check failed: {result_api.status.value.replace('_', ' ')}. See Settings > Metadata.",
        )


async def run_live_check(key: str, *, manual: bool = False) -> ProbeResult:
    from pullbox.tasks.metadata_task import scheduled_locg

    lock = _locks[key]
    if lock.locked():
        return ProbeResult(False, Signal.WAITING, "A check is already running.")
    async with lock:
        result = await probe(
            key, get_session_factory(), get_settings(), scheduled_locg(), manual=manual
        )
        if key != "comicvine_api":
            await run_health_refresh(component="metadata", sample=result.sample)
        logger.info(
            "provider_health_complete",
            source=key,
            manual=manual,
            attempted=result.attempted,
            state=result.state,
            response_time_ms=result.sample.response_time_ms if result.sample else None,
        )
        return result
