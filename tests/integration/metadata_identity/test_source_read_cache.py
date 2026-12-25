"""Durable source response reuse never stands in for identity verification."""

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, update

from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.schemas.metadata_sources import (
    CatalogCover,
    EditionChoices,
    MetadataFetch,
    ProviderIssueRead,
    ProviderSeriesRead,
    SourceCapability,
    SourceStatus,
)
from pullbox.services.metadata_read_cache import MetadataReadCache

MODIFIED = "Mon, 28 Sep 2026 10:00:00 GMT"


def response(source=Source.METRON_API, identifier="42", title="Remote series"):
    return MetadataFetch[ProviderSeriesRead](
        status=SourceStatus.OK,
        validator=MODIFIED,
        data=ProviderSeriesRead(
            source=source,
            identity_namespace=source.identity_namespace,
            external_id=identifier,
            title=title,
        ),
    )


def read(cache, loader, *, source=Source.METRON_API, revision=1, page=1, revalidate=False):
    def validate(row):
        assert row.source is source and row.external_id == "42"
        assert row.title

    return cache.get(
        source,
        revision,
        SourceCapability.SERIES_DETAILS,
        "42",
        page,
        MetadataFetch[ProviderSeriesRead],
        loader,
        validate,
        conditional=True,
        revalidate=revalidate,
    )


async def test_restart_reuses_snapshot_then_revalidates_outside_transactions(identity_probe_db):
    engine, factory, _ = identity_probe_db
    now = datetime.now(UTC)
    calls = []

    async def load(validator):
        assert engine.pool.checkedout() == 0
        calls.append(validator)
        if validator:
            return MetadataFetch(status=SourceStatus.NOT_MODIFIED, validator=validator)
        return response()

    first = await read(MetadataReadCache(factory, now=lambda: now), load)
    first.data.title = "Local mutation"
    second = await read(MetadataReadCache(factory, now=lambda: now), load)
    assert calls == [None]
    assert second.data.title == "Remote series"
    now += timedelta(minutes=6)
    await read(MetadataReadCache(factory, now=lambda: now), load)
    assert calls == [None]
    third = await read(MetadataReadCache(factory, now=lambda: now), load, revalidate=True)
    assert third.status is SourceStatus.OK and third.data == second.data
    assert calls == [None, MODIFIED]
    async with factory() as session:
        row = await session.scalar(select(Entry))
        assert row.fetched_at == now
        assert row.provider_name == "metron_api"


async def test_refresh_persists_issue_credits_after_hits_on_two_providers(identity_probe_db):
    from pullbox.schemas.creator import billing

    _, factory, _ = identity_probe_db
    now = datetime.now(UTC)
    cache = MetadataReadCache(factory, now=lambda: now)
    model = MetadataFetch[ProviderIssueRead]
    credits = billing("317", "A. Artist", "Cover Artist")

    async def fetch(source, *, refresh=False):
        async def load(validator):
            return model(
                status=SourceStatus.OK,
                data=ProviderIssueRead(
                    source=source,
                    identity_namespace=source.identity_namespace,
                    external_id="42",
                    series_external_id="1",
                    issue_number_text="2",
                    creator_credits=credits if refresh else (),
                ),
            )

        return await cache.get(
            source,
            1,
            SourceCapability.ISSUE_DETAILS,
            "42",
            1,
            model,
            load,
            lambda row: None,
            conditional=False,
            revalidate=refresh,
        )

    sources = (Source.COMICVINE_API, Source.METRON_API)
    for source in sources:
        await fetch(source)
    now += timedelta(minutes=1)
    for source in sources:
        assert await cache.peek_issue(source, 1, "42") is not None
    assert (await fetch(Source.METRON_API, refresh=True)).data.creator_credits == credits

    fresh_reader = MetadataReadCache(factory, now=lambda: now)
    stored = await fresh_reader.peek_issue(Source.METRON_API, 1, "42")
    assert stored is not None and stored[1].creator_credits == credits
    async with factory() as session:
        other = await session.scalar(select(Entry).where(Entry.provider_name == "comicvine_api"))
        assert other.updated_at == now
        assert other.fetched_at < now


@pytest.mark.parametrize("source", [Source.METRON_API, Source.COMICVINE_API])
async def test_cover_listings_survive_shared_cache_but_stay_private(identity_probe_db, source):
    from pullbox.schemas.creator import billing

    _, factory, _ = identity_probe_db
    cover = (
        CatalogCover(
            category="other",
            name="Alternate",
            image_url="https://static.metron.cloud/media/b.jpg",
            price="5.99",
            barcode="123456789012",
            sku="M-B",
        )
        if source == Source.METRON_API
        else CatalogCover(
            category="artwork", name="Artwork", image_url="https://comicvine.gamespot.com/b.jpg"
        )
    )
    profile = ProviderIssueRead(
        source=source,
        identity_namespace=source.identity_namespace,
        external_id="42",
        series_external_id="1",
        issue_number_text="2",
        alternate_covers=(cover,),
        creator_credits=billing("317", "A. Artist", "Cover Artist"),
    )
    model = MetadataFetch[ProviderIssueRead]
    calls = []

    async def load(validator):
        calls.append(validator)
        if validator:
            return model(status=SourceStatus.NOT_MODIFIED, validator=validator)
        return model(status=SourceStatus.OK, validator=MODIFIED, data=profile)

    for revalidate in (False, False, True):
        cache = MetadataReadCache(factory)
        result = await cache.get(
            source,
            1,
            SourceCapability.ISSUE_DETAILS,
            "42",
            1,
            model,
            load,
            lambda row: None,
            conditional=True,
            revalidate=revalidate,
        )
        assert result.data.alternate_covers == (cover,)
        assert "alternate_covers" not in result.model_dump_json()
        assert "creator_credits" not in result.model_dump_json()
        assert result.data.creator_credits == profile.creator_credits
        assert (await cache.peek_issue(source, 1, "42"))[
            1
        ].creator_credits == profile.creator_credits
        assert (await cache.peek_issue(source, 1, "42"))[1].alternate_covers == (cover,)
    assert calls == [None, MODIFIED]


@pytest.mark.parametrize(
    "previous",
    [
        {},
        {"edition_choices": 1},
        {"featured_names": 1, "edition_choices": 1, "alternative_number": 1},
    ],
)
async def test_metron_issue_refresh_upgrades_older_snapshots_once(identity_probe_db, previous):
    _, factory, _ = identity_probe_db
    cache = MetadataReadCache(factory)
    source = Source.METRON_API
    operation = SourceCapability.ISSUE_DETAILS
    model = MetadataFetch[ProviderIssueRead]
    profile = ProviderIssueRead(
        source=source,
        identity_namespace=source.identity_namespace,
        external_id="42",
        series_external_id="1",
        issue_number_text="41",
    )
    old = model(status=SourceStatus.OK, validator=MODIFIED, data=profile)
    request = {
        "source": source.value,
        "revision": 1,
        "operation": operation.value,
        "external_id": "42",
        "page": 1,
        **previous,
    }
    key = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
    await cache._store(source, key, request, old.model_dump_json().encode(), datetime.now(UTC))
    calls = []

    async def load(validator):
        calls.append(validator)
        if validator:
            return model(status=SourceStatus.NOT_MODIFIED, validator=validator)
        profile.edition_choices = EditionChoices(prices="2.99 USD")
        profile.alternative_number_choice = "0150-X"
        return model(status=SourceStatus.OK, validator=MODIFIED, data=profile)

    for _ in range(2):
        await cache.get(
            source,
            1,
            operation,
            "42",
            1,
            model,
            load,
            lambda row: None,
            conditional=True,
            revalidate=True,
        )
    assert calls == [None, MODIFIED]
    cached = await cache.peek_issue(source, 1, "42")
    assert cached[1].edition_choices.prices == "2.99 USD"
    assert cached[1].alternative_number_choice == "0150-X"


async def test_legacy_issue_stays_usable_until_creator_discovery_gets_new_data(identity_probe_db):
    _, factory, _ = identity_probe_db
    source = Source.METRON_API
    model = MetadataFetch[ProviderIssueRead]
    issue = ProviderIssueRead(
        source=source,
        identity_namespace=source.identity_namespace,
        external_id="42",
        series_external_id="1",
        issue_number_text="2",
        title="Still useful",
    )
    calls = []

    async def load(validator):
        calls.append(validator)
        if len(calls) == 2:
            return model(status=SourceStatus.TIMEOUT)
        return model(status=SourceStatus.OK, validator=MODIFIED, data=issue)

    async def read_issue(*, discovery=False):
        cache = MetadataReadCache(factory, require_creator_snapshot=discovery)
        return await cache.get(
            source,
            1,
            SourceCapability.ISSUE_DETAILS,
            "42",
            1,
            model,
            load,
            lambda _: None,
            conditional=True,
        )

    await read_issue()
    async with factory.begin() as session:
        entry = await session.scalar(select(Entry))
        data = dict(entry.payload["data"])
        del data["creator_credits"]
        entry.payload = {**entry.payload, "data": data}

    old = await read_issue()
    assert "creator_credits" not in old.data.model_fields_set
    assert (await read_issue(discovery=True)).status is SourceStatus.TIMEOUT
    assert (await read_issue()).data.title == "Still useful"
    assert calls == [None, None]
    for _ in range(2):
        current = await read_issue(discovery=True)
        assert "creator_credits" in current.data.model_fields_set
        assert current.data.creator_credits == ()
    assert calls == [None, None, None]


async def test_editor_does_not_replay_gcd_notes_in_summary(identity_probe_db):
    _, factory, _ = identity_probe_db
    cache = MetadataReadCache(factory)
    source = Source.GCD_API_V2
    request = {
        "source": source.value,
        "revision": 1,
        "operation": SourceCapability.ISSUE_DETAILS.value,
        "external_id": "41815",
        "page": 1,
    }
    key = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
    old = MetadataFetch[ProviderIssueRead](
        status=SourceStatus.OK,
        validator=MODIFIED,
        data=ProviderIssueRead(
            source=source,
            identity_namespace=source.identity_namespace,
            external_id="41815",
            series_external_id="1",
            issue_number_text="1",
            description="On-sale date from DC Releases #28.",
        ),
    )
    await cache._store(source, key, request, old.model_dump_json().encode(), datetime.now(UTC))
    assert await cache.peek_issue(source, 1, "41815") is None


async def test_editor_peek_only_returns_an_existing_exact_series_response(identity_probe_db):
    _, factory, _ = identity_probe_db
    now = datetime.now(UTC)
    cache = MetadataReadCache(factory, now=lambda: now)
    assert await cache.peek_series(Source.METRON_API, 1, "42") is None

    async def load(_validator):
        return response()

    await read(cache, load)
    checked, profile = await cache.peek_series(Source.METRON_API, 1, "42")
    assert checked == now and profile.title == "Remote series"
    assert await cache.peek_series(Source.GCD_API_V2, 1, "42") is None
    assert await cache.peek_series(Source.METRON_API, 2, "42") is None
    assert await cache.peek_series(Source.METRON_API, 1, "43") is None
    now += timedelta(days=6)
    assert await cache.peek_series(Source.METRON_API, 1, "42")
    now += timedelta(days=1)
    assert await cache.peek_series(Source.METRON_API, 1, "42") is None


async def test_revision_source_and_page_are_separate_cache_keys(identity_probe_db):
    _, factory, _ = identity_probe_db
    cache = MetadataReadCache(factory)
    calls = []
    for source, revision, page in [
        (Source.METRON_API, 1, 1),
        (Source.METRON_API, 2, 1),
        (Source.METRON_API, 2, 2),
        (Source.COMICVINE_API, 2, 2),
    ]:

        async def load(validator, source=source):
            calls.append(validator)
            return response(source)

        await read(cache, load, source=source, revision=revision, page=page)
        await read(cache, load, source=source, revision=revision, page=page)
    assert calls == [None] * 4
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(Entry)) == 4


async def test_explicit_refresh_checks_upstream_and_outage_never_becomes_cached_success(
    identity_probe_db,
):
    _, factory, _ = identity_probe_db
    cache = MetadataReadCache(factory)
    calls = []
    outcome = response()

    async def load(validator):
        calls.append(validator)
        return outcome

    await read(cache, load)
    outcome = MetadataFetch(status=SourceStatus.RATE_LIMITED, retry_after_seconds=60)
    failed = await read(cache, load, revalidate=True)
    assert failed.status is SourceStatus.RATE_LIMITED and failed.data is None
    outcome = response(title="Updated")
    updated = await read(cache, load, revalidate=True)
    assert updated.data.title == "Updated"
    assert calls == [None, MODIFIED, MODIFIED]


async def test_missing_is_short_lived_and_not_modified_without_snapshot_is_rejected(
    identity_probe_db,
):
    _, factory, _ = identity_probe_db
    now = datetime.now(UTC)
    cache = MetadataReadCache(factory, now=lambda: now)
    calls = []
    outcome = MetadataFetch(status=SourceStatus.NOT_FOUND)

    async def load(validator):
        calls.append(validator)
        return outcome

    await read(cache, load)
    await read(cache, load)
    assert len(calls) == 1
    now += timedelta(seconds=31)
    outcome = MetadataFetch(status=SourceStatus.NOT_MODIFIED, validator=MODIFIED)
    result = await read(cache, load)
    assert result.status is SourceStatus.INCOMPATIBLE_RESPONSE
    assert calls == [None, None]


async def test_corrupt_cache_is_ignored_not_given_to_consumer(identity_probe_db):
    _, factory, _ = identity_probe_db
    cache = MetadataReadCache(factory)
    calls = []

    async def load(validator):
        calls.append(validator)
        return response()

    await read(cache, load)
    async with factory.begin() as session:
        await session.execute(
            update(Entry).values(payload={"status": "ok", "data": {"external_id": "99"}})
        )
    assert (await read(cache, load)).data.external_id == "42"
    assert calls == [None, None]


async def test_concurrent_requests_share_fetch_but_one_cancel_does_not_cancel_other(
    identity_probe_db,
):
    _, factory, _ = identity_probe_db
    started, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def load(validator):
        calls.append(validator)
        started.set()
        await finish.wait()
        return response()

    first = asyncio.create_task(read(MetadataReadCache(factory), load))
    second = asyncio.create_task(read(MetadataReadCache(factory), load))
    try:
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.sleep(0.05)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        finish.set()
        assert (await second).data.title == "Remote series"
        assert calls == [None]
    finally:
        first.cancel()
        second.cancel()
        await asyncio.gather(first, second, return_exceptions=True)


async def test_last_cancel_drains_request_and_does_not_store(identity_probe_db):
    _, factory, _ = identity_probe_db
    started, stopped = asyncio.Event(), asyncio.Event()

    async def load(validator):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    running = asyncio.create_task(read(MetadataReadCache(factory), load))
    try:
        await asyncio.wait_for(started.wait(), 2)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert stopped.is_set()
        async with factory() as session:
            assert await session.scalar(select(func.count()).select_from(Entry)) == 0
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def _cap_cache_at_two_responses(factory, monkeypatch):
    from pullbox.services import metadata_cache_policy as policy

    # Freeze the budget after two real responses, including any legacy row already present.
    async with factory() as session:
        rows = (await session.execute(select(Entry.cache_kind, policy.entry_bytes(session)))).all()
    assert sum(kind == policy.READ_KIND for kind, _ in rows) == 2
    budget = sum(size for _, size in rows)
    monkeypatch.setattr(policy, "capacity", lambda: budget)


async def test_hits_preserve_recent_responses_without_extending_freshness(
    identity_probe_db, monkeypatch
):
    _, factory, _ = identity_probe_db
    start = now = datetime.now(UTC)
    cache = MetadataReadCache(factory, now=lambda: now)

    async def load(validator):
        return response(title="X" * 640)

    for revision in (1, 2, 1, 3):
        await read(cache, load, revision=revision)
        if revision == 2:
            await _cap_cache_at_two_responses(factory, monkeypatch)
        now += timedelta(seconds=1)
    async with factory() as session:
        kept = {e.request["revision"]: e.fetched_at for e in await session.scalars(select(Entry))}
        assert kept == {1: start, 3: start + timedelta(seconds=3)}


async def test_storage_limits_do_not_evict_legacy_cache_or_save_oversized_entries(
    identity_probe_db, monkeypatch
):
    _, factory, _ = identity_probe_db
    now = datetime.now(UTC)
    async with factory.begin() as session:
        session.add(
            Entry(
                provider_name="comicvine",
                cache_kind="get_series",
                cache_key="legacy",
                updated_at=now + timedelta(seconds=10),
                request={},
                payload={},
                fetched_at=now,
                expires_at=now + timedelta(days=1),
            )
        )
    cache = MetadataReadCache(factory, now=lambda: now)

    async def load(validator):
        return response(title="X" * 640)

    for revision in range(1, 5):
        await read(cache, load, revision=revision)
        if revision == 2:
            await _cap_cache_at_two_responses(factory, monkeypatch)
        now += timedelta(seconds=1)
    async with factory() as session:
        entries = list(await session.scalars(select(Entry)))
        assert len(entries) == 3
        assert any(entry.cache_key == "legacy" for entry in entries)
        assert sorted(entry.request["revision"] for entry in entries if entry.request) == [3, 4]

    async def huge(validator):
        return response(title="x" * (257 * 1024))

    assert (await read(cache, huge, revision=5)).status is SourceStatus.OK
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(Entry)) == 3


async def test_registry_cache_is_inert_for_disabled_source_and_explicit_validator_stays_raw(
    identity_probe_db,
):
    from pydantic import SecretStr

    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from pullbox.services.metadata_sources import SourceRuntime
    from tests.unit.test_metadata_discovery import Adapter, registration, runtime

    _, factory, _ = identity_probe_db
    calls = []

    class Detail(Adapter):
        async def series(self, identifier, *, validator=None):
            calls.append(validator)
            if validator:
                return MetadataFetch(status=SourceStatus.NOT_MODIFIED, validator=validator)
            return response()

    adapter = Detail(Source.METRON_API)
    policy = runtime(Source.METRON_API, revision=1).policy
    current = SourceRuntime(policy, SecretStr("test-source-cache-token"))
    registry = MetadataSourceRegistry(
        [current],
        read_cache=MetadataReadCache(factory),
        factories={Source.METRON_API: registration(adapter, capabilities=list(SourceCapability))},
    )
    await registry.series(Source.METRON_API, "42")
    await registry.series(Source.METRON_API, "42")
    assert calls == [None]
    policy.enabled = False
    assert (await registry.series(Source.METRON_API, "42")).status is SourceStatus.DISABLED
    assert calls == [None]
    policy.enabled = True
    raw = await registry.series(Source.METRON_API, "42", validator=MODIFIED)
    assert raw.status is SourceStatus.NOT_MODIFIED and raw.data is None
    assert calls == [None, MODIFIED]
    assert adapter.closed == 2


async def test_cache_wait_is_part_of_registry_deadline(identity_probe_db, monkeypatch):
    from pydantic import SecretStr

    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from pullbox.services.metadata_sources import SourceRuntime
    from tests.unit.test_metadata_discovery import Adapter, registration, runtime

    _, factory, _ = identity_probe_db
    cache = MetadataReadCache(factory)
    stopped = asyncio.Event()

    async def slow(*args):
        try:
            await asyncio.sleep(0.3)
            return None
        finally:
            stopped.set()

    monkeypatch.setattr(cache, "_load", slow)
    adapter = Adapter(Source.METRON_API)
    registry = MetadataSourceRegistry(
        [
            SourceRuntime(
                runtime(Source.METRON_API, revision=1).policy, SecretStr("test-cache-deadline")
            )
        ],
        factories={Source.METRON_API: registration(adapter, capabilities=list(SourceCapability))},
        read_cache=cache,
        total_timeout=0.03,
    )
    started = asyncio.get_running_loop().time()
    result = await registry.series(Source.METRON_API, "42")
    assert result.status is SourceStatus.TIMEOUT
    assert asyncio.get_running_loop().time() - started < 0.2
    assert stopped.is_set()
    assert adapter.closed == 0
