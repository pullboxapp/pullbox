"""Bounded, application-local provider candidate snapshots."""

import asyncio
import hashlib
import json
import math
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from pullbox.core import metadata_cache_metrics as metrics
from pullbox.core.metadata_identity import MetadataSource
from pullbox.schemas.metadata_sources import (
    SeriesDiscoveryQuery,
    SeriesDiscoveryRead,
    SourceStatus,
    StoryArcDiscoveryQuery,
    StoryArcDiscoveryRead,
)
from pullbox.services.metadata_sources import SourceRuntime


class MetadataSearchBusyError(RuntimeError):
    """Too many different interactive metadata searches are already running."""


def discovery_cache_key(
    query: SeriesDiscoveryQuery | StoryArcDiscoveryQuery,
    runtime: Sequence[SourceRuntime],
    *,
    catalog_generation: str | None,
    gcd_api_enabled: bool,
    gcd_generation: str | None = None,
) -> str:
    request = query.model_dump(mode="json")
    request["query"] = " ".join(query.query.split()).casefold()
    if query.sources is not None:
        request["sources"] = sorted(query.sources)
    payload = {
        "contract": "series-search-v1"
        if isinstance(query, SeriesDiscoveryQuery)
        else "arc-search-v1",
        "query": request,
        "sources": [
            {
                **item.policy.model_dump(
                    mode="json",
                    include={
                        "source",
                        "revision",
                        "enabled",
                        "priority",
                        "domain_priorities",
                        "credential_configured",
                        "configuration_status",
                    },
                ),
                "unavailable": item.unavailable,
            }
            for item in sorted(runtime, key=lambda item: item.policy.source)
        ],
        "catalog_generation": catalog_generation,
        "gcd_generation": gcd_generation,
        "gcd_api_enabled": gcd_api_enabled,
    }
    # This digest identifies public search/configuration snapshots, not credentials.
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


@dataclass
class _Flight:
    task: asyncio.Task[bytes]
    waiters: int = 0


@dataclass(frozen=True, slots=True)
class _Entry:
    payload: bytes
    sources: frozenset[str]
    expires_at: float
    gcd_retry_at: float | None


class MetadataSearchCache:
    def __init__(
        self,
        *,
        max_entries: int = 32,
        max_bytes: int = 8 * 1024 * 1024,
        max_pending: int = 4,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if not 1 <= max_entries <= 128 or not 1 <= max_bytes <= 32 * 1024 * 1024:
            raise ValueError("Search snapshot storage must be bounded")
        if not 1 <= max_pending <= 8:
            raise ValueError("Search admission must be bounded")
        self.max_entries, self.max_bytes, self.max_pending = max_entries, max_bytes, max_pending
        self.clock = clock or time.monotonic
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        self._bytes = 0
        self._pending: dict[tuple[str, int], _Flight] = {}
        self._generation = 0
        self._cleared: dict[str, int] = {}

    def _discard(self, key: str) -> None:
        self._bytes -= len(self._entries.pop(key).payload)

    def invalidate(self, provider: str) -> None:
        self._generation += 1
        self._cleared[provider] = self._generation
        for key, entry in list(self._entries.items()):
            if provider in entry.sources:
                self._discard(key)

    async def _load(
        self,
        key: str,
        generation: int,
        loader: Callable[[], Awaitable[SeriesDiscoveryRead | StoryArcDiscoveryRead]],
        *,
        cache_result: bool,
    ) -> bytes:
        started = self.clock()
        result = await loader()
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise asyncio.CancelledError
        payload = result.model_dump_json().encode()
        sources = frozenset(s.source.value for s in result.sources)
        if any(self._cleared.get(name, 0) > generation for name in sources):
            return payload
        # Account admission already prevents requests during a cooldown. Reusing
        # its snapshot would freeze the countdown or outlive a short local wait.
        if any(
            source.source in {MetadataSource.METRON_API, MetadataSource.COMICVINE_API}
            and source.retry_after_seconds
            for source in result.sources
        ):
            cache_result = False
        if cache_result and len(payload) <= self.max_bytes:
            complete = bool(result.results) and all(
                source.status in {SourceStatus.OK, SourceStatus.EMPTY} and not source.truncated
                for source in result.sources
            )
            received = self.clock()
            expires_at = received + (300 if complete else 30)
            gcd_delay = next(
                (
                    s.retry_after_seconds
                    for s in result.sources
                    if s.source is MetadataSource.GCD_API_V2 and s.retry_after_seconds
                ),
                None,
            )
            gcd_retry_at = None
            if gcd_delay is not None:
                # GCD may have reported the hold anywhere during a multi-source
                # search. Age the notice from receipt, but evict at the earliest
                # possible deadline. Account admission still governs any probe.
                gcd_retry_at = received + gcd_delay
                expires_at = min(expires_at, started + gcd_delay)
                if expires_at <= received:
                    return payload
            while self._entries and (
                len(self._entries) >= self.max_entries
                or self._bytes + len(payload) > self.max_bytes
            ):
                self._discard(next(iter(self._entries)))
            if key in self._entries:
                self._discard(key)
            self._entries[key] = _Entry(payload, sources, expires_at, gcd_retry_at)
            self._bytes += len(payload)
        return payload

    async def get(
        self,
        key: str,
        loader: Callable[[], Awaitable[SeriesDiscoveryRead]],
        *,
        cache_result: bool = True,
    ) -> SeriesDiscoveryRead:
        return await self._get(SeriesDiscoveryRead, key, loader, cache_result=cache_result)

    async def get_arcs(
        self,
        key: str,
        loader: Callable[[], Awaitable[StoryArcDiscoveryRead]],
        *,
        cache_result: bool = True,
    ) -> StoryArcDiscoveryRead:
        return await self._get(StoryArcDiscoveryRead, key, loader, cache_result=cache_result)

    async def _get[T: (SeriesDiscoveryRead, StoryArcDiscoveryRead)](
        self,
        model: type[T],
        key: str,
        loader: Callable[[], Awaitable[SeriesDiscoveryRead | StoryArcDiscoveryRead]],
        *,
        cache_result: bool,
    ) -> T:
        now = self.clock()
        for expired in [key for key, entry in self._entries.items() if entry.expires_at <= now]:
            self._discard(expired)
        cached = self._entries.get(key) if cache_result else None
        if cached is not None:
            self._entries.move_to_end(key)
            snapshot = model.model_validate_json(cached.payload)
            for source in snapshot.sources:
                if source.status in {SourceStatus.OK, SourceStatus.EMPTY} and source.source in {
                    MetadataSource.COMICVINE_API,
                    MetadataSource.METRON_API,
                    MetadataSource.GCD_API_V2,
                }:
                    metrics.hits[source.source.value] += 1
            if cached.gcd_retry_at is not None:
                for source in snapshot.sources:
                    if source.source is MetadataSource.GCD_API_V2 and source.retry_after_seconds:
                        source.retry_after_seconds = math.ceil(cached.gcd_retry_at - now)
            return snapshot
        flight_key = (key, self._generation)
        flight = self._pending.get(flight_key)
        if flight is not None and flight.task.cancelling():
            raise MetadataSearchBusyError("The previous search is stopping. Try again shortly.")
        if flight is None:
            if len(self._pending) >= self.max_pending:
                raise MetadataSearchBusyError(
                    "Other metadata searches are running. Try again shortly."
                )
            flight = _Flight(
                asyncio.create_task(
                    self._load(key, self._generation, loader, cache_result=cache_result)
                )
            )
            self._pending[flight_key] = flight
        flight.waiters += 1
        try:
            payload = await asyncio.shield(flight.task)
            return model.model_validate_json(payload)
        finally:
            flight.waiters -= 1
            if not flight.waiters:
                if not flight.task.done():
                    flight.task.cancel()
                try:
                    await asyncio.gather(flight.task, return_exceptions=True)
                finally:
                    if self._pending.get(flight_key) is flight:
                        self._pending.pop(flight_key)
