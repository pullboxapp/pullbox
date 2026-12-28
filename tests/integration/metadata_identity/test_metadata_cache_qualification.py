"""Offline operator cleanup, including interruption and cold database reconnects."""

from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from sqlalchemy import event, select

from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.providers.metadata.locg import CatalogPage, LocgDiscovery, Publication
from pullbox.schemas.metadata_sources import SourcePolicyWrite
from pullbox.services import metadata_cache_admin as admin
from pullbox.services.locg_cache import LocgStore, missing_primary_covers
from pullbox.services.metadata_cache_policy import response_gate
from pullbox.services.metadata_sources import save_source_policy
from pullbox.ui.utilities_routes import clear_metadata_cache
from tests.integration.metadata_identity.test_metadata_cache_inventory import api, entry
from tests.integration.metadata_identity.test_metadata_cache_lifecycle import request

PROVIDER_NAMES = {
    "comicvine": ("comicvine_api", "comicvine"),
    "metron": ("metron_api",),
    "gcd": ("gcd_api_v2",),
    "locg": ("locg",),
}


async def snapshot(factory):
    async with factory() as db:
        rows = (await db.execute(select(Entry.__table__))).mappings()
        return {(r.provider_name, r.cache_kind, r.cache_key): dict(r) for r in rows}


async def configure(db, source):
    for revision in (0, 1):
        await save_source_policy(
            db, source, SourcePolicyWrite(revision=revision, enabled=False, priority=10)
        )


def selected(target, key, row, now):
    provider, kind, _ = key
    if kind not in {
        "source-read-v1",
        "get_issue",
        "locg-detail-v1",
        "locg-search-v1",
        "locg-catalog-v1",
    }:
        return False
    if target == "expired":
        return row["expires_at"] <= now
    if target == "obsolete":
        return row["expires_at"] > now and row["request"].get("revision") == 1
    return provider in PROVIDER_NAMES[target]


@pytest.mark.parametrize("target", ["obsolete", "expired", *PROVIDER_NAMES])
async def test_operator_clear_is_atomic_scoped_and_repeatable_after_reconnect(
    identity_probe_db, target
):
    engine, factory, _ = identity_probe_db
    now = datetime.now(UTC)
    store = LocgStore(factory, now=lambda: now)
    await store.save_page(
        CatalogPage(
            series_id=23, offset=0, items=(Publication(id=12, title="Test #1", cover_id=None),)
        ),
        "current",
    )
    async with factory.begin() as db:
        for source in (Source.COMICVINE_API, Source.METRON_API, Source.GCD_API_V2):
            await configure(db, source)
            db.add_all(
                [
                    api(source, 1, "12", now),
                    api(source, 2, "12", now),
                    api(source, 1, "13", now, age=721),
                ]
            )
        db.add_all(
            [
                entry("comicvine", "get_issue", "12", now),
                entry("locg", "locg-detail-v1", "23:12", now, age=721, ttl=2160),
                entry("locg", "locg-search-v1", "query", now, age=25, ttl=24),
                entry("locg", "locg-budget-v1", "hold", now, age=721),
                entry("locg", "locg-artwork-budget-v1", "quota", now),
                entry("metron_api", "metron-quota-v1", "quota", now, age=721),
                entry("gcd_api_v2", "unknown-kind", "12", now),
                entry("library", "series-provider-sync-v1", "job", now),
                entry("artwork", "library-artwork-v1", "art", now),
            ]
        )

    baseline = await snapshot(factory)
    async with factory() as db:
        report = await admin.report(db, locg=False)
        assert (report.reusable, report.retained, report.obsolete, report.expired) == (5, 1, 3, 4)
        assert report.count == 13
    assert await snapshot(factory) == baseline

    reader = Mock(spec=LocgDiscovery)
    search = Mock()
    req = request(locg_discovery=reader, metadata_search_cache=search)
    gates = {k: response_gate(engine, names[0]) for k, names in PROVIDER_NAMES.items()}
    generations = {key: gate.generation for key, gate in gates.items()}

    def interrupt(_session):
        raise RuntimeError("simulated commit failure")

    with pytest.raises(RuntimeError, match="simulated commit failure"):
        async with factory() as db:
            event.listen(db.sync_session, "before_commit", interrupt)
            await clear_metadata_cache(req, None, db, target)
    await engine.dispose()
    assert await snapshot(factory) == baseline
    reader.clear_responses.assert_not_called()
    search.invalidate.assert_not_called()
    assert {key: gate.generation for key, gate in gates.items()} == generations

    expected = {k: v for k, v in baseline.items() if not selected(target, k, v, now)}
    assert len(expected) < len(baseline)
    for _ in range(2):
        async with factory() as db:
            result = await clear_metadata_cache(req, None, db, target)
            assert result.status_code == 303
        await engine.dispose()
        remaining = await snapshot(factory)
        if target == "locg":
            hold = remaining.pop(("locg", "locg-missing-cover-v1", "23:12"))
            assert hold["request"] == hold["payload"] == {}
            assert hold["expires_at"] == baseline["locg", "locg-catalog-v1", "23:0"]["expires_at"]
        assert remaining == expected
        async with factory() as db:
            assert await missing_primary_covers(db, 23, {"12"}, now) == {"12"}
            full = await admin.report(db, locg=False)
            compact = await admin.report(db, locg=False, detailed=False)
            assert full.count == report.count - (len(baseline) - len(expected))
            assert (full.count, full.expired, full.size) == (
                compact.count,
                compact.expired,
                compact.size,
            )
            assert [(r.key, r.count, r.expired, r.size) for r in full.rows] == [
                (r.key, r.count, r.expired, r.size) for r in compact.rows
            ]
        for key, gate in gates.items():
            assert (gate.generation is not generations[key]) == (target == key)
        if target == "locg":
            reader.clear_responses.assert_called_once_with()
        else:
            reader.clear_responses.assert_not_called()
        if target in {"obsolete", "expired", "locg"}:
            search.invalidate.assert_not_called()
        else:
            search.invalidate.assert_called_once_with(PROVIDER_NAMES[target][0])
        reader.reset_mock()
        search.reset_mock()


async def test_interrupted_multi_batch_cleanup_does_not_commit_a_partial_clear(identity_probe_db):
    engine, factory, _ = identity_probe_db
    now = datetime.now(UTC)
    source = Source.METRON_API
    async with factory.begin() as db:
        await configure(db, source)
        db.add_all(api(source, 1, str(n), now) for n in range(1, 806))
        db.add(api(source, 2, "1", now))
    before = await snapshot(factory)
    deletes = 0

    def interrupt(_conn, _cursor, _statement, _parameters, context, _many):
        nonlocal deletes
        if context.isdelete:
            deletes += 1
            if deletes == 2:
                raise RuntimeError("interrupted cleanup")

    with pytest.raises(RuntimeError, match="interrupted cleanup"):
        async with factory() as db:
            connection = await db.connection()
            event.listen(connection.sync_connection, "after_cursor_execute", interrupt)
            await admin.clear(db, "obsolete")
    await engine.dispose()
    assert await snapshot(factory) == before
    async with factory() as db:
        report = await admin.report(db, locg=False)
        assert report.obsolete == 805
        await admin.clear(db, "obsolete")
    await engine.dispose()
    async with factory() as db:
        after = await admin.report(db, locg=False)
        assert after.count == after.reusable == 1
        assert after.size == report.size - report.obsolete_size
