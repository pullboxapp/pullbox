"""Persistent normalized source reads with source-bound conditional validators."""

from __future__ import annotations

import asyncio
import hashlib
import json
import weakref
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import batched
from typing import TYPE_CHECKING, Literal

import structlog
from sqlalchemy import case, delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from pullbox.core import metadata_cache_metrics as metrics
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.providers.metadata.gcd_numbers import normalize_gcd_issue
from pullbox.schemas.metadata_sources import (
    MetadataFetch,
    MetadataPage,
    ProviderIssueRead,
    ProviderSeriesRead,
    ProviderStoryArcRead,
    SourceCapability,
    SourceStatus,
)
from pullbox.services import metadata_cache_policy as policy

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterable

    from pullbox.services.metadata_discovery import MetadataSourceRegistry

logger = structlog.get_logger(__name__)
_KIND = policy.READ_KIND
_MAX_BYTES = 256 * 1024
_COVER_SOURCES = {MetadataSource.COMICVINE_API, MetadataSource.METRON_API}


def has_creator_snapshot(issue: ProviderIssueRead) -> bool:
    """An explicit empty list means the adapter checked for structured billing."""
    return "creator_credits" in issue.model_fields_set


def _needs_gcd_facts(data: object) -> bool:
    if isinstance(data, MetadataPage):
        return any(_needs_gcd_facts(item) for item in data.results)
    if isinstance(data, ProviderSeriesRead):
        return data.issue_count == 1 and data.edition_catalog is None
    return (
        isinstance(data, ProviderIssueRead)
        and data.issue_number_text == "[nn]"
        and data.edition_printing is None
    )


def _cache_payload[T](result: MetadataFetch[T], *, cache_hit: bool = False) -> bytes:
    # Restore private edition evidence only in the internal source cache.
    issue = result.data
    if isinstance(issue, MetadataPage):
        rows = [
            (i, row.edition_printing)
            for i, row in enumerate(issue.results)
            if isinstance(row, ProviderIssueRead)
            and row.source is MetadataSource.GCD_API_V2
            and row.edition_printing
            and row.issue_number_text == "[nn]"
        ]
        if not rows:
            return result.model_dump_json().encode()
        payload = result.model_dump(mode="json")
        for i, printing in rows:
            payload["data"]["results"][i]["edition_printing"] = asdict(printing)
    elif (
        isinstance(issue, ProviderSeriesRead)
        and issue.source is MetadataSource.GCD_API_V2
        and issue.edition_catalog
    ):
        payload = result.model_dump(mode="json")
        payload["data"]["edition_catalog"] = asdict(issue.edition_catalog)
    elif not isinstance(issue, ProviderIssueRead):
        return result.model_dump_json().encode()
    elif issue.source in _COVER_SOURCES:
        # Empty distinguishes a complete read from old data.
        payload = result.model_dump(mode="json")
        if not cache_hit or has_creator_snapshot(issue):
            payload["data"]["creator_credits"] = [
                item.model_dump(mode="json", exclude_none=True) for item in issue.creator_credits
            ]
        payload["data"]["alternate_covers"] = [
            cover.model_dump(mode="json", exclude_none=True) for cover in issue.alternate_covers
        ]
    elif issue.source is MetadataSource.GCD_API_V2:
        payload = result.model_dump(mode="json")
        if issue.edition_printing:
            payload["data"]["edition_printing"] = asdict(issue.edition_printing)
        if issue.indexed_contents:
            payload["data"]["indexed_contents"] = [
                {
                    **entry.model_dump(mode="json"),
                    "credits": [
                        c.model_dump(mode="json", exclude_none=True) for c in entry.credits
                    ],
                    "genres": list(entry.genres),
                }
                for entry in issue.indexed_contents
            ]
    else:
        return result.model_dump_json().encode()
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()


def _from_cache[T](model: type[MetadataFetch[T]], payload: object) -> MetadataFetch[T]:
    # Preserve strict tuple types in indexed contents when SQLite/PostgreSQL
    # materializes the JSON arrays as Python lists.
    if (
        isinstance(payload, dict)
        and isinstance(payload.get("data"), dict)
        and "indexed_contents" in payload["data"]
    ):
        result = model.model_validate_json(json.dumps(payload))
    else:
        result = model.model_validate(payload)
    # Older GCD cache entries retain the complete designation but lack a match key.
    data = result.data
    if (
        isinstance(data, ProviderIssueRead)
        and data.source is MetadataSource.GCD_API_V2
        and data.indexed_contents
    ):
        # Older cache writers included text stories in the main cast.
        from pullbox.providers.metadata.gcd_cast import indexed_cast

        data.featured_names = indexed_cast(data.indexed_contents)
    for row in data.results if isinstance(data, MetadataPage) else [data]:
        if (
            isinstance(row, ProviderIssueRead)
            and row.source in {MetadataSource.GCD_LOCAL, MetadataSource.GCD_API_V2}
            and row.issue_number_key is None
            and row.gcd_number is None
        ):
            # Local reads and API catalogs filter variants. Old API details did not
            # cache that distinction, so recheck those annotated records upstream.
            detail = isinstance(data, ProviderIssueRead)
            normalize_gcd_issue(
                row,
                detail=detail,
                variant=None if detail and row.source is MetadataSource.GCD_API_V2 else False,
            )
    return result


def search_key(query: str, *filters: object) -> str:
    normalized = " ".join(query.split()).casefold()
    return hashlib.sha256(json.dumps([normalized, *filters]).encode()).hexdigest()


def _address(
    source: MetadataSource, revision: int, capability: SourceCapability, identifier: str, page: int
) -> tuple[str, dict[str, object]]:
    request: dict[str, object] = {
        "source": source.value,
        "revision": revision,
        "operation": capability.value,
        "external_id": identifier,
        "page": page,
    }
    # Revalidate only after the cached detail includes all current editor choices.
    if source is MetadataSource.METRON_API and capability is SourceCapability.SERIES_DETAILS:
        request["series_genres"] = 1
    if (
        capability is SourceCapability.ISSUE_DETAILS
        and source is not MetadataSource.COMICVINE_LOCAL
    ):
        request["featured_names"] = 1
    if source is MetadataSource.METRON_API and capability is SourceCapability.ISSUE_DETAILS:
        request["edition_choices"] = 1
        request["alternative_number"] = 1
    # Older GCD issue responses put editorial notes in the summary, even on a 304.
    if source in {MetadataSource.GCD_API_V2, MetadataSource.GCD_LOCAL} and capability in {
        SourceCapability.ISSUE_LIST,
        SourceCapability.ISSUE_DETAILS,
        SourceCapability.STORY_ARC_ISSUES,
    }:
        request["issue_notes"] = 1
    return _request_key(request), request


def _request_key(request: dict[str, object]) -> str:
    # A public cache identity, not an authentication or password digest.
    return hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()


def response_status(
    source: MetadataSource, revision: int, key: str, request: dict[str, object]
) -> Literal["reusable", "obsolete", "retained", "unverified"]:
    """Classify the lookup identity only. Never assume an unknown format is obsolete."""
    if not revision or not isinstance(request, dict) or request.get("source") != source.value:
        return "unverified"
    saved, page, identifier = (
        request.get("revision"),
        request.get("page"),
        request.get("external_id"),
    )
    if (
        type(saved) is not int
        or not 0 < saved <= revision
        or type(page) is not int
        or page < 0
        or not isinstance(identifier, str)
        or not identifier
    ):
        return "unverified"
    operation = request.get("operation")
    if not isinstance(operation, str):
        return "unverified"
    try:
        capability = SourceCapability(operation)
    except ValueError:
        return "unverified"
    expected, current = _address(source, saved, capability, identifier, page)
    if request == current and key == expected:
        return "reusable" if saved == revision else "obsolete"
    # Older readers may predate a required field marker. Preserve newer or
    # damaged keys rather than guessing whether another reader needs them.
    if (
        request.keys() < current.keys()
        and all(current[k] == v for k, v in request.items())
        and key == _request_key(request)
    ):
        # cover_sources can still read image URLs without the newer editor markers.
        if (
            saved == revision
            and source in {MetadataSource.METRON_API, MetadataSource.COMICVINE_API}
            and capability in {SourceCapability.SERIES_DETAILS, SourceCapability.ISSUE_DETAILS}
        ):
            return "retained"
        return "obsolete"
    return "unverified"


@dataclass
class _Flight:
    task: asyncio.Task[bytes]
    waiters: int = 0


@dataclass
class _Coordinator:
    pending: dict[tuple[str, bool, bool, object], _Flight] = field(default_factory=dict)


# Coordinators do not retain engines; active fetches own their sessions and are
# drained when their final waiter leaves. Separate application DBs never share.
_coordinators: weakref.WeakKeyDictionary[AsyncEngine, _Coordinator] = weakref.WeakKeyDictionary()


async def cached_metron_issue_pages(
    session: AsyncSession, revision: int, series_id: str, identifiers: set[str]
) -> dict[str, str]:
    """Read previously verified detail slugs in batches, without a request per issue."""
    return {
        row.external_id: row.resource_url
        async for row in cached_issue_details(
            session, MetadataSource.METRON_API, revision, identifiers
        )
        if row.resource_url and row.series_external_id == series_id
    }


async def cached_issue_details(
    session: AsyncSession, source: MetadataSource, revision: int, identifiers: set[str]
) -> AsyncIterator[ProviderIssueRead]:
    """Read current, source-bound issue evidence without network fallback or cache writes."""
    now = datetime.now(UTC)
    for batch in batched(identifiers, 400):
        requests = dict(
            _address(source, revision, SourceCapability.ISSUE_DETAILS, identifier, 1)
            for identifier in batch
        )
        rows = await session.execute(
            select(Entry.cache_key, Entry.request, Entry.payload).where(
                Entry.provider_name == source.value,
                Entry.cache_kind == _KIND,
                Entry.cache_key.in_(requests.keys()),
                Entry.fetched_at <= now,
                Entry.expires_at > now,
            )
        )
        for key, request, payload in rows:
            if request != requests[key]:
                continue
            row = _validated_detail(
                source, request["external_id"], MetadataFetch[ProviderIssueRead], payload
            )
            if row:
                yield row


def source_read_cache(
    session: AsyncSession, *, require_creator_snapshot: bool = False
) -> MetadataReadCache | None:
    """Use the caller's database without borrowing its transaction."""
    if not isinstance(session.bind, AsyncEngine):
        return None
    return MetadataReadCache(
        async_sessionmaker(session.bind, class_=type(session), expire_on_commit=False),
        require_creator_snapshot=require_creator_snapshot,
    )


def _validated_detail[T: (ProviderSeriesRead, ProviderStoryArcRead, ProviderIssueRead)](
    source: MetadataSource, identifier: str, model: type[MetadataFetch[T]], payload: object
) -> T | None:
    try:
        result = _from_cache(model, payload)
    except ValueError:
        return None
    row = result.data
    if (
        result.status is not SourceStatus.OK
        or row is None
        or row.external_id != identifier
        or row.source != source
        or row.identity_namespace != source.identity_namespace
    ):
        return None
    return row


@dataclass(frozen=True)
class SeriesCacheRead:
    profile: ProviderSeriesRead | None = None
    checked: datetime | None = None
    reason: Literal["expired", "invalid", "conflict"] | None = None


async def series_comparison(
    session: AsyncSession, source: MetadataSource, revision: int, identifier: str
) -> SeriesCacheRead:
    """Diagnose a current-key miss without touching the cache or reading expired payloads."""
    key, request = _address(source, revision, SourceCapability.SERIES_DETAILS, identifier, 1)
    now = datetime.now(UTC)
    row = (
        await session.execute(
            select(
                Entry.request,
                Entry.fetched_at,
                Entry.expires_at,
                case((Entry.expires_at > now, Entry.payload)),
            ).where(
                Entry.provider_name == source.value,
                Entry.cache_kind == _KIND,
                Entry.cache_key == key,
            )
        )
    ).one_or_none()
    if row is None:
        return SeriesCacheRead()
    recorded, checked, expires, payload = row
    if recorded != request or checked > now:
        return SeriesCacheRead(reason="invalid")
    if expires <= now:
        return SeriesCacheRead(reason="expired")
    try:
        result = _from_cache(MetadataFetch[ProviderSeriesRead], payload)
    except ValueError:
        return SeriesCacheRead(reason="invalid")
    if result.status != SourceStatus.OK or result.data is None:
        return SeriesCacheRead(reason="invalid")
    profile = result.data
    if (profile.source, profile.identity_namespace, profile.external_id) != (
        source,
        source.identity_namespace,
        identifier,
    ):
        return SeriesCacheRead(reason="conflict")
    return SeriesCacheRead(profile, checked)


async def comparison_times(
    session: AsyncSession,
    registry: MetadataSourceRegistry,
    profiles: Iterable[ProviderSeriesRead | ProviderIssueRead],
    started: datetime,
) -> dict[MetadataSource, datetime]:
    """A cache-first refresh must not date a reused detail as a new upstream check."""
    if not registry.read_cache:
        return {}
    requests = {}
    for profile in profiles:
        source = profile.source
        if source not in registry.runtime or source in {
            MetadataSource.COMICVINE_LOCAL,
            MetadataSource.GCD_LOCAL,
        }:
            continue
        capability = (
            SourceCapability.SERIES_DETAILS
            if isinstance(profile, ProviderSeriesRead)
            else SourceCapability.ISSUE_DETAILS
        )
        key, request = _address(
            source,
            registry.runtime[source].policy.cache_revision,
            capability,
            profile.external_id,
            1,
        )
        requests[key] = (source, request)
    if not requests:
        return {}
    rows = await session.execute(
        select(Entry.cache_key, Entry.provider_name, Entry.request, Entry.fetched_at).where(
            Entry.cache_kind == _KIND,
            Entry.cache_key.in_(requests),
            Entry.fetched_at < started,
            Entry.expires_at > started,
        )
    )
    return {
        requests[key][0]: checked
        for key, name, request, checked in rows
        if requests[key] == (name, request)
    }


async def retained_detail[T: (ProviderSeriesRead, ProviderIssueRead)](
    session: AsyncSession,
    source: MetadataSource,
    revision: int,
    identifier: str,
    capability: SourceCapability,
    model: type[MetadataFetch[T]],
) -> T | None:
    """Read evidence in the caller's transaction without a cache touch or upstream fetch."""
    key, request = _address(source, revision, capability, identifier, 1)
    now = datetime.now(UTC)
    stored = (
        await session.execute(
            select(Entry.request, Entry.payload).where(
                Entry.provider_name == source.value,
                Entry.cache_kind == _KIND,
                Entry.cache_key == key,
                Entry.fetched_at <= now,
                Entry.expires_at > now,
            )
        )
    ).one_or_none()
    if stored is None or stored.request != request:
        return None
    return _validated_detail(source, identifier, model, stored.payload)


class MetadataReadCache:
    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        *,
        now: Callable[[], datetime] | None = None,
        require_creator_snapshot: bool = False,
    ) -> None:
        self.factory = factory
        self.now = now or (lambda: datetime.now(UTC))
        self.require_creator_snapshot = require_creator_snapshot
        engine = factory.kw.get("bind")
        if not isinstance(engine, AsyncEngine):
            raise ValueError("Source cache requires its own engine-bound sessions")
        self.coordinator = _coordinators.setdefault(engine, _Coordinator())

    async def _load(
        self, source: MetadataSource, key: str
    ) -> tuple[datetime, dict[str, object]] | None:
        try:
            async with asyncio.timeout(2), self.factory() as session:
                row = await session.scalar(
                    select(Entry).where(
                        Entry.provider_name == source.value,
                        Entry.cache_kind == _KIND,
                        Entry.cache_key == key,
                        Entry.expires_at > self.now(),
                    )
                )
                if row is None or row.fetched_at > self.now():
                    return None
                policy.touch(session, row, self.now())
                return row.fetched_at, row.payload
        except (SQLAlchemyError, TimeoutError):
            logger.warning("metadata_read_cache_unavailable", source=source.value)
            return None

    async def peek_series(
        self, source: MetadataSource, revision: int, identifier: str
    ) -> tuple[datetime, ProviderSeriesRead] | None:
        return await self._peek_detail(
            source,
            revision,
            identifier,
            SourceCapability.SERIES_DETAILS,
            MetadataFetch[ProviderSeriesRead],
        )

    async def peek_story_arc(
        self, source: MetadataSource, revision: int, identifier: str
    ) -> tuple[datetime, ProviderStoryArcRead] | None:
        return await self._peek_detail(
            source,
            revision,
            identifier,
            SourceCapability.STORY_ARC_DETAILS,
            MetadataFetch[ProviderStoryArcRead],
        )

    async def peek_issue(
        self, source: MetadataSource, revision: int, identifier: str
    ) -> tuple[datetime, ProviderIssueRead] | None:
        return await self._peek_detail(
            source,
            revision,
            identifier,
            SourceCapability.ISSUE_DETAILS,
            MetadataFetch[ProviderIssueRead],
        )

    async def _peek_detail[T: (ProviderSeriesRead, ProviderStoryArcRead, ProviderIssueRead)](
        self,
        source: MetadataSource,
        revision: int,
        identifier: str,
        capability: SourceCapability,
        model: type[MetadataFetch[T]],
    ) -> tuple[datetime, T] | None:
        """Show a retained detail response without refreshing it or extending its lifetime."""
        key, _ = _address(source, revision, capability, identifier, 1)
        stored = await self._load(source, key)
        if stored is None:
            return None
        row = _validated_detail(source, identifier, model, stored[1])
        if row is None:
            return None
        metrics.hits[source.value] += 1
        return stored[0], row

    async def discard_issue_list(
        self, source: MetadataSource, revision: int, identifier: str
    ) -> None:
        """Individual pages passed validation but cannot form a consistent catalog."""
        try:
            async with asyncio.timeout(2), self.factory.begin() as session:
                await session.execute(
                    delete(Entry)
                    .where(
                        Entry.provider_name == source.value,
                        Entry.cache_kind == _KIND,
                        Entry.request["operation"].as_string() == SourceCapability.ISSUE_LIST.value,
                        Entry.request["revision"].as_integer() == revision,
                        Entry.request["external_id"].as_string() == identifier,
                    )
                    .execution_options(synchronize_session=False)
                )
        except (SQLAlchemyError, TimeoutError):
            logger.warning("metadata_read_cache_unavailable", source=source.value)

    async def peek_list_page[T](
        self,
        source: MetadataSource,
        revision: int,
        identifier: str,
        page: int,
        model: type[MetadataFetch[T]],
    ) -> T | None:
        """Consult a larger cached catalog without starting a network request."""
        capability = SourceCapability.ISSUE_LIST
        key, _ = _address(source, revision, capability, identifier, page)
        stored = await self._load(source, key)
        if stored is None or not stored[0] <= self.now() < stored[0] + policy.lifetime(
            capability.value
        ):
            return None
        try:
            result = _from_cache(model, stored[1])
        except (ValueError, TypeError):
            return None
        if result.status is not SourceStatus.OK or result.data is None:
            return None
        metrics.hits[source.value] += 1
        return result.data

    async def _store(
        self,
        source: MetadataSource,
        key: str,
        request: dict[str, object],
        payload: bytes,
        fetched_at: datetime,
    ) -> None:
        if len(payload) > _MAX_BYTES:
            return
        try:
            async with asyncio.timeout(2), self.factory.begin() as session:
                insert = (
                    pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
                )
                decoded = json.loads(payload)
                data = decoded.get("data") or {}
                operation = str(request["operation"])
                empty = operation in {"series_search", "story_arc_search"} and not data.get(
                    "results"
                )
                ttl = (
                    timedelta(seconds=15)
                    if decoded["status"] == SourceStatus.NOT_FOUND
                    else policy.lifetime(operation, empty=empty)
                )
                statement = insert(Entry).values(
                    provider_name=source.value,
                    cache_kind=_KIND,
                    cache_key=key,
                    request=request,
                    payload=decoded,
                    fetched_at=fetched_at,
                    updated_at=fetched_at,
                    expires_at=fetched_at + ttl,
                )
                await session.execute(
                    statement.on_conflict_do_update(
                        index_elements=[Entry.provider_name, Entry.cache_kind, Entry.cache_key],
                        set_={
                            "payload": statement.excluded.payload,
                            "fetched_at": statement.excluded.fetched_at,
                            "updated_at": statement.excluded.updated_at,
                            "expires_at": statement.excluded.expires_at,
                        },
                        where=Entry.fetched_at <= statement.excluded.fetched_at,
                    )
                )
                await policy.trim(
                    session, fetched_at, len(json.dumps(decoded)) + len(json.dumps(request))
                )
        except (SQLAlchemyError, TimeoutError):
            logger.warning("metadata_read_cache_store_failed", source=source.value)

    async def _fetch[T](
        self,
        gate: policy.ResponseGate,
        generation: object,
        source: MetadataSource,
        key: str,
        request: dict[str, object],
        model: type[MetadataFetch[T]],
        loader: Callable[[str | None], Awaitable[MetadataFetch[T]]],
        validate: Callable[[T], None],
        *,
        conditional: bool,
        revalidate: bool,
    ) -> bytes:
        stored = await self._load(source, key)
        cached = None
        if stored is not None:
            try:
                cached = _from_cache(model, stored[1])
                if cached.status is SourceStatus.OK and cached.data is not None:
                    validate(cached.data)
                elif cached.status is not SourceStatus.NOT_FOUND or cached.data is not None:
                    raise ValueError("Invalid cached response")
                validator = cached.validator
                if validator is not None and (
                    not 1 <= len(validator) <= 128
                    or any(ord(char) < 32 or ord(char) > 126 for char in validator)
                ):
                    raise ValueError("Invalid cached validator")
            except (ValueError, TypeError, AttributeError):
                cached = None
        # A validator cannot upgrade a pre-registry issue. Ordinary reads can
        # still use it, but approved discovery needs a full detail response.
        if (
            cached is not None
            and source in _COVER_SOURCES
            and isinstance(cached.data, ProviderIssueRead)
            and not has_creator_snapshot(cached.data)
            and (self.require_creator_snapshot or revalidate)
        ):
            cached = None
        # A 304 cannot restore the base-printing evidence missing from older caches.
        if (
            cached is not None
            and source is MetadataSource.GCD_API_V2
            and _needs_gcd_facts(cached.data)
        ):
            cached = None
        if cached is not None and stored is not None and not revalidate:
            ttl = (
                policy.lifetime(str(request["operation"]))
                if cached.status is SourceStatus.OK
                else timedelta(seconds=15)
            )
            if stored[0] <= self.now() < stored[0] + ttl:
                metrics.hits[source.value] += 1
                return _cache_payload(cached, cache_hit=True)
        # A 304 cannot supply the missing cover list on a pre-upgrade snapshot.
        if (
            cached is not None
            and source in _COVER_SOURCES
            and isinstance(cached.data, ProviderIssueRead)
            and "alternate_covers" not in cached.data.model_fields_set
        ):
            conditional = False
        validator = (
            cached.validator
            if cached is not None and cached.data is not None and conditional
            else None
        )
        started_at = self.now()
        result = await loader(validator)
        if result.status is SourceStatus.NOT_MODIFIED:
            if cached is None or cached.data is None or validator is None:
                return model(status=SourceStatus.INCOMPATIBLE_RESPONSE).model_dump_json().encode()
            result = cached
        if result.status is SourceStatus.OK:
            if result.data is None:
                return model(status=SourceStatus.INCOMPATIBLE_RESPONSE).model_dump_json().encode()
            validate(result.data)
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise asyncio.CancelledError
        payload = _cache_payload(result)
        if result.status in {SourceStatus.OK, SourceStatus.NOT_FOUND}:
            async with gate.lock:
                if gate.generation is generation:
                    await self._store(source, key, request, payload, started_at)
        return payload

    async def get[T](
        self,
        source: MetadataSource,
        revision: int,
        capability: SourceCapability,
        identifier: str,
        page: int,
        model: type[MetadataFetch[T]],
        loader: Callable[[str | None], Awaitable[MetadataFetch[T]]],
        validate: Callable[[T], None],
        *,
        conditional: bool,
        revalidate: bool = False,
    ) -> MetadataFetch[T]:
        key, request = _address(source, revision, capability, identifier, page)
        gate = policy.response_gate(self.factory.kw["bind"], source.value)
        generation = gate.generation
        flight_key = (key, revalidate, self.require_creator_snapshot, generation)
        flight = self.coordinator.pending.get(flight_key)
        if flight is not None and flight.task.cancelling():
            return model(status=SourceStatus.UNAVAILABLE, retry_after_seconds=1)
        if flight is None:
            if len(self.coordinator.pending) >= 8:
                return model(status=SourceStatus.UNAVAILABLE, retry_after_seconds=1)
            flight = _Flight(
                asyncio.create_task(
                    self._fetch(
                        gate,
                        generation,
                        source,
                        key,
                        request,
                        model,
                        loader,
                        validate,
                        conditional=conditional,
                        revalidate=revalidate,
                    )
                )
            )
            self.coordinator.pending[flight_key] = flight
        flight.waiters += 1
        try:
            return model.model_validate_json(await asyncio.shield(flight.task))
        finally:
            flight.waiters -= 1
            if not flight.waiters:
                if not flight.task.done():
                    flight.task.cancel()
                try:
                    await asyncio.gather(flight.task, return_exceptions=True)
                finally:
                    if self.coordinator.pending.get(flight_key) is flight:
                        self.coordinator.pending.pop(flight_key)
