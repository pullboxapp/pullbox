"""Response reuse, operator clears and cover evidence across readers."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.providers.metadata.comicvine import ComicVineProvider
from pullbox.providers.metadata.locg import (
    CatalogPage,
    CatalogPreviewError,
    LocgDiscovery,
    Publication,
    SeriesHit,
    SeriesPage,
)
from pullbox.schemas.metadata_sources import (
    SeriesDiscoveryQuery,
    SourcePolicyWrite,
    SourcePriorityWrite,
)
from pullbox.services import metadata_cache_admin as admin
from pullbox.services import metadata_cache_policy as policy
from pullbox.services.comicvine_persistent_cache import PersistentComicVineCacheProvider
from pullbox.services.locg_cache import LocgStore, missing_primary_covers
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_read_cache import MetadataReadCache
from pullbox.services.metadata_search_cache import MetadataSearchCache
from pullbox.services.metadata_sources import (
    SourceRuntime,
    read_source_policies,
    save_source_policy,
    save_source_priorities,
)
from pullbox.ui.utilities_routes import clear_metadata_cache
from tests.integration.metadata_identity.test_source_read_cache import read, response
from tests.unit.test_metadata_discovery import Adapter, registration, row, runtime


def request(**state):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(**state)), headers={})


def registry(factory, adapter, config):
    source = adapter.source
    return MetadataSourceRegistry(
        [SourceRuntime(config, SecretStr("offline"))],
        factories={source: registration(adapter)},
        read_cache=MetadataReadCache(factory),
        gcd_api_enabled=True,
    )


@pytest.mark.parametrize("source", [Source.METRON_API, Source.COMICVINE_API, Source.GCD_API_V2])
async def test_priority_reuses_raw_response_but_settings_changes_do_not(identity_probe_db, source):
    _, factory, _ = identity_probe_db
    adapter = Adapter(source)
    query = SeriesDiscoveryQuery(query="Capes")
    async with factory.begin() as db:
        initial = await save_source_policy(
            db,
            source,
            SourcePolicyWrite(revision=0, enabled=True, priority=10),
            gcd_api_enabled=True,
        )
    await registry(factory, adapter, initial).discover(query)
    for index in (1, 2):
        async with factory.begin() as db:
            rows = await read_source_policies(db)
            await save_source_priorities(
                db,
                SourcePriorityWrite(
                    order=["locg", *(p.source for p in reversed(rows))],
                    revisions={p.source: p.revision for p in rows},
                    domain_orders={"core": [p.source for p in rows] + ["locg"]},
                ),
            )
        async with factory() as db:
            current = next(p for p in await read_source_policies(db) if p.source == source)
        assert current.revision == initial.revision + index
        assert (await registry(factory, adapter, current).discover(query)).results
        assert adapter.calls == [0]
    async with factory.begin() as db:
        changed = await save_source_policy(
            db,
            source,
            SourcePolicyWrite(
                revision=current.revision,
                enabled=True,
                priority=current.priority,
                credential=SecretStr("replacement-test-key"),
            ),
            gcd_api_enabled=True,
        )
    await registry(factory, adapter, changed).discover(query)
    assert adapter.calls == [0, 0]


async def test_only_current_detail_follows_priority_and_rollback(identity_probe_db):
    _, factory, _ = identity_probe_db
    source = Source.METRON_API
    cache = MetadataReadCache(factory)
    async with factory.begin() as db:
        for revision in (0, 1):
            await save_source_policy(
                db,
                source,
                SourcePolicyWrite(
                    revision=revision,
                    enabled=True,
                    priority=10,
                    credential=SecretStr(f"synthetic-{revision}"),
                ),
            )
    for rev in (1, 2):
        await read(cache, AsyncMock(return_value=response(title=f"Version {rev}")), revision=rev)
    for commit in (False, True):
        async with factory() as db:
            policies = await read_source_policies(db)
            assert next(p for p in policies if p.source == source).revision == 2
            await save_source_priorities(
                db,
                SourcePriorityWrite(
                    order=list(reversed(list(Source))),
                    revisions={p.source: p.revision for p in policies},
                ),
            )
            if commit:
                await db.commit()
            else:
                await db.rollback()
        async with factory() as db:
            policy_row = next(p for p in await read_source_policies(db) if p.source == source)
        assert policy_row.revision == (3 if commit else 2)
        assert policy_row.cache_revision == 2
        hit = await cache.peek_series(source, policy_row.cache_revision, "42")
        assert hit and hit[1].title == "Version 2"


@pytest.mark.parametrize("action", ["clear", "evict"])
async def test_cover_evidence_survives_response_loss_until_replaced_or_expired(
    identity_probe_db, monkeypatch, action
):
    _, factory, _ = identity_probe_db
    now = datetime.now(UTC)
    store = LocgStore(factory, now=lambda: now)
    missing = Publication(id=71, title="Example #1", cover_id=None)
    page = CatalogPage(series_id=43, offset=0, items=(missing,), total=1)
    await store.save_page(page, "first")
    async with factory() as db:
        assert await missing_primary_covers(db, 43, {"71"}, now) == {"71"}
        if action == "clear":
            await admin.clear(db, "locg")
        else:
            with monkeypatch.context() as patch:
                patch.setattr(policy, "capacity", lambda: 1)
                await policy.trim(db, now, 0)
                await db.commit()
    assert await LocgStore(factory).page(43, 0, "first") is None
    async with factory() as db:
        assert not (await admin.report(db, locg=True)).size
        marker = (await db.scalars(select(Entry).where(Entry.provider_name == "locg"))).one()
        assert marker.cache_key == "43:71" and marker.request == marker.payload == {}
        assert marker.expires_at == now + timedelta(days=90)
        assert await missing_primary_covers(db, 43, {"71", "72"}, now) == {"71"}
        assert not await missing_primary_covers(db, 44, {"71"}, now)
        assert not await missing_primary_covers(db, 43, {"71"}, now + timedelta(days=90))
    now += timedelta(seconds=1)
    real = missing.model_copy(update={"cover_id": 71})
    await store.save_page(page.model_copy(update={"items": (real,)}), "second")
    async with factory() as db:
        assert not await missing_primary_covers(db, 43, {"71"}, now)
        await admin.clear(db, "locg")
        assert not await missing_primary_covers(db, 43, {"71"}, now)


async def test_clear_retains_only_current_catalog_primary_placeholders(identity_probe_db):
    _, factory, _ = identity_probe_db
    store = LocgStore(factory)
    first = Publication(id=71, title="Example #1", cover_id=71)
    second = Publication(id=72, title="Example #2", cover_id=None)
    variant = Publication(id=73, title="Variant", variant_of=72, cover_id=None)
    old = Publication(id=74, title="Previous catalog", cover_id=None)
    await store.save_page(CatalogPage(series_id=43, offset=3, items=(old,)), "old")
    await store.save_page(CatalogPage(series_id=43, offset=0, items=(first,), more=True), "new")
    await store.save_page(CatalogPage(series_id=43, offset=1, items=(second, variant)), "new")
    async with factory() as db:
        await admin.clear(db, "locg")
        await admin.clear(db, "locg")
        assert await missing_primary_covers(
            db, 43, {"71", "72", "73", "74"}, datetime.now(UTC)
        ) == {"72"}


async def test_clear_during_search_does_not_restore_either_layer(identity_probe_db):
    _, factory, _ = identity_probe_db
    gate = asyncio.Event()
    source = Source.METRON_API
    adapter = Adapter(source, wait=gate)
    search = MetadataSearchCache()
    config = runtime(source, revision=1).policy
    query = SeriesDiscoveryQuery(query="Capes")

    async def load():
        return await registry(factory, adapter, config).discover(query)

    pending = asyncio.create_task(search.get("query", load))
    await asyncio.wait_for(adapter.started.wait(), 2)
    async with factory() as db:
        await clear_metadata_cache(request(metadata_search_cache=search), None, db, "metron")
    gate.set()
    assert (await pending).results
    async with factory() as db:
        assert not await db.scalar(select(Entry.id).where(policy.RESPONSES))
    assert (await search.get("query", load)).results
    assert (await load()).results
    assert adapter.calls == [0, 0]


async def test_new_lookup_does_not_join_or_get_overwritten_by_pre_clear_lookup(identity_probe_db):
    _, factory, _ = identity_probe_db
    source = Source.METRON_API
    config = runtime(source, revision=1).policy
    query = SeriesDiscoveryQuery(query="Capes")
    search = MetadataSearchCache()
    gate = asyncio.Event()
    old = Adapter(source, rows=[row(source, title="Old")], wait=gate)
    new = Adapter(source, rows=[row(source, title="New")])

    async def load():
        return await registry(factory, new, config).discover(query)

    original = asyncio.create_task(
        search.get("k", lambda: registry(factory, old, config).discover(query))
    )
    await asyncio.wait_for(old.started.wait(), 2)
    try:
        async with factory() as db:
            await clear_metadata_cache(request(metadata_search_cache=search), None, db, "metron")
        assert (await asyncio.wait_for(search.get("k", load), 2)).results[0].title == "New"
    finally:
        gate.set()
        await original
    assert (await search.get("k", load)).results[0].title == "New"
    assert (await load()).results[0].title == "New"
    assert new.calls == [0]


async def test_cleared_locg_catalog_does_not_reappear_after_pending_page(identity_probe_db):
    _, factory, _ = identity_probe_db
    gate, started = asyncio.Event(), asyncio.Event()

    async def page(parent, offset):
        started.set()
        await gate.wait()
        return CatalogPage(
            series_id=parent, offset=offset, items=(Publication(id=71, title="Capes #1"),)
        )

    provider = AsyncMock()
    provider.catalog.side_effect = page
    discovery = LocgDiscovery(provider, store=LocgStore(factory))
    pending = asyncio.create_task(discovery.linked_catalog(SeriesHit(id=43, title="Capes"), 1))
    await asyncio.wait_for(started.wait(), 2)
    async with factory() as db:
        await clear_metadata_cache(request(locg_discovery=discovery), None, db, "locg")
    gate.set()
    with pytest.raises(CatalogPreviewError, match="cleared"):
        await pending
    async with factory() as db:
        assert not await db.scalar(select(Entry.id).where(policy.RESPONSES))


async def test_global_comicvine_search_cannot_repopulate_after_clear(
    identity_probe_db, monkeypatch
):
    from pullbox.providers.metadata import comicvine

    monkeypatch.setattr(comicvine, "_GLOBAL_SERIES_SEARCH_CACHE", {})
    monkeypatch.setattr(comicvine, "_GLOBAL_SERIES_SEARCH_INFLIGHT", {})
    _, factory, _ = identity_probe_db
    gate, started = asyncio.Event(), asyncio.Event()
    provider = ComicVineProvider(api_key="synthetic", rate_limit=999999)

    async def lookup(*args, **kwargs):
        started.set()
        await gate.wait()
        return {"number_of_total_results": 0, "results": []}

    stub = AsyncMock(side_effect=lookup)
    monkeypatch.setattr(provider, "_request", stub)
    try:
        pending = asyncio.create_task(provider.search_series_globally("Offline race"))
        await asyncio.wait_for(started.wait(), 2)
        async with factory() as db:
            await clear_metadata_cache(request(), None, db, "comicvine")
        gate.set()
        await pending
        await provider.search_series_globally("Offline race")
        assert stub.await_count == 2
    finally:
        gate.set()
        await provider.close()


@pytest.mark.parametrize("locg", [True, False])
async def test_clear_during_other_searches(identity_probe_db, locg):
    _, factory, _ = identity_probe_db
    gate, started = asyncio.Event(), asyncio.Event()

    async def lookup(*args, **kwargs):
        started.set()
        await gate.wait()
        if locg:
            return SeriesPage(items=(SeriesHit(id=43, title="Capes"),), total=1)
        return []

    provider = AsyncMock()
    provider.series.side_effect = provider.search_series.side_effect = lookup
    discovery = LocgDiscovery(provider, store=LocgStore(factory))
    legacy = PersistentComicVineCacheProvider(provider, factory)
    pending = asyncio.create_task(
        discovery.search("Capes", series_only=True) if locg else legacy.search_series("Capes")
    )
    await asyncio.wait_for(started.wait(), 2)
    async with factory() as db:
        await clear_metadata_cache(
            request(locg_discovery=discovery), None, db, "locg" if locg else "comicvine"
        )
    gate.set()
    await pending
    async with factory() as db:
        assert not await db.scalar(select(Entry.id).where(policy.RESPONSES))
    assert not (await discovery.search("Capes", cached_only=True)).groups
    if locg:
        assert (await discovery.search("Capes", series_only=True)).groups
        assert provider.series.await_count == 2
    else:
        await legacy.search_series("Capes")
        assert provider.search_series.await_count == 2
