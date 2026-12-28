"""Inventory and selective metadata cache cleanup on both supported databases."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.schemas.metadata_sources import SourceCapability as Cap
from pullbox.schemas.metadata_sources import SourcePolicyWrite, SourcePriorityWrite
from pullbox.services import metadata_cache_admin as admin
from pullbox.services.metadata_cache_policy import READ_KIND
from pullbox.services.metadata_read_cache import _address, _request_key
from pullbox.services.metadata_sources import (
    read_source_policies,
    save_source_policy,
    save_source_priorities,
)


def entry(name, kind, key, now, *, request=None, age=1, ttl=720):
    return Entry(
        provider_name=name,
        cache_kind=kind,
        cache_key=key,
        request=request or {},
        payload={"private": "not for display"},
        fetched_at=now - timedelta(hours=age),
        expires_at=now + timedelta(hours=ttl - age),
    )


def api(source, revision, identifier, now, **kwargs):
    key, request = _address(source, revision, Cap.ISSUE_DETAILS, identifier, 1)
    return entry(source.value, READ_KIND, key, now, request=request, **kwargs)


async def test_inventory_and_cleanup_keep_current_keys_and_time_limited_evidence(identity_probe_db):
    _, factory, _ = identity_probe_db
    now = datetime.now(UTC)
    source = Source.METRON_API
    async with factory.begin() as db:
        for revision in (0, 1):
            await save_source_policy(
                db, source, SourcePolicyWrite(revision=revision, enabled=True, priority=10)
            )
        await save_source_priorities(
            db,
            SourcePriorityWrite(
                order=list(Source),
                revisions={p.source: p.revision for p in await read_source_policies(db)},
            ),
        )
        old = api(source, 1, "1", now)
        db.add_all(
            [
                old,
                api(source, 2, "1", now),
                api(source, 1, "2", now, age=721),
                api(source, 5, "3", now),
                entry(source.value, READ_KIND, "unknown", now),
                entry("comicvine", "get_issue", "legacy", now),
                entry("locg", "locg-catalog-v1", "123:0", now, age=24, ttl=2160),
                entry("locg", "locg-catalog-v1", "456:0", now, age=23, ttl=2160),
                entry("locg", "locg-detail-v1", "123:50", now, age=720, ttl=2160),
                entry("locg", "locg-detail-v1", "123:51", now, age=719, ttl=2160),
                entry("locg", "locg-detail-v1", "123:52", now, age=2161, ttl=2160),
                entry("locg", "locg-search-v1", "q", now, age=25, ttl=24),
                entry("locg", "locg-missing-cover-v1", "123:50", now),
                entry("locg", "locg-budget-v1", "budget", now),
                entry("library", "series-provider-sync-v1", "job", now),
                entry("artwork", "library-artwork-v1", "art", now),
            ]
        )
        await db.flush()
        obsolete_id = old.id
    async with factory() as db:
        before = set(await db.scalars(select(Entry.id).where(Entry.expires_at > now)))
        report = await admin.report(db, locg=False)
        assert (report.reusable, report.retained, report.obsolete, report.expired) == (4, 2, 1, 3)
        assert report.unverified == 2
        assert report.obsolete_size > 0 and report.expired_size > 0
        assert sum(row.count for row in report.rows) == 12
        locg = next(row for row in report.rows if row.key == "locg")
        assert (locg.reusable, locg.retained, locg.obsolete, locg.expired) == (2, 2, 0, 2)
        await admin.clear(db, "expired")
        clean = await admin.report(db, locg=True)
        assert clean.expired == clean.expired_size == 0
        assert clean.size == report.size - report.expired_size
        assert clean.obsolete == 1
        assert set(await db.scalars(select(Entry.id))) == before
        await admin.clear(db, "obsolete")
        await admin.clear(db, "obsolete")
        assert set(await db.scalars(select(Entry.id))) == before - {obsolete_id}
        after = await admin.report(db, locg=True)
        assert after.size == clean.size - report.obsolete_size
        assert after.obsolete == after.obsolete_size == 0
        assert after.expired == 0
        assert after.retained == 2
        assert after.reusable == 4


async def test_clear_obsolete_rechecks_the_current_policy_not_a_prior_report(identity_probe_db):
    _, factory, _ = identity_probe_db
    now = datetime.now(UTC)
    source = Source.COMICVINE_API
    async with factory.begin() as db:
        db.add(api(source, 1, "5", now))
    async with factory() as db:
        assert (await admin.report(db, locg=False)).obsolete == 0
        await admin.clear(db, "obsolete")
        assert await db.scalar(select(Entry.id)) is not None
    async with factory.begin() as db:
        for rev in (0, 1):
            await save_source_policy(
                db, source, SourcePolicyWrite(revision=rev, enabled=True, priority=10)
            )
    async with factory() as db:
        assert (await admin.report(db, locg=False)).obsolete == 1
        await admin.clear(db, "obsolete")
        assert not await db.scalar(select(Entry.id))


async def test_obsolete_format_clear_protects_artwork_evidence_and_unknown_keys(identity_probe_db):
    _, factory, _ = identity_probe_db
    now = datetime.now(UTC)
    async with factory.begin() as db:
        for source in (Source.METRON_API, Source.COMICVINE_API, Source.GCD_API_V2):
            await save_source_policy(
                db, source, SourcePolicyWrite(revision=0, enabled=False, priority=10)
            )
            key, req = _address(source, 1, Cap.ISSUE_DETAILS, "9", 1)
            del req["featured_names"]
            # The artwork reader still uses older detail formats at this revision.
            db.add(entry(source.value, READ_KIND, _request_key(req), now, request=req))
            db.add(entry(source.value, READ_KIND, key, now, request=req))
            newer = {**req, "future_field": 1}
            db.add(entry(source.value, READ_KIND, _request_key(newer), now, request=newer))
    async with factory() as db:
        report = await admin.report(db, locg=False)
        assert (report.obsolete, report.retained, report.unverified) == (1, 2, 6)
        summary = await admin.report(db, locg=False, detailed=False)
        assert (summary.size, summary.count) == (report.size, report.count)
        await admin.clear(db, "obsolete")
        after = await admin.report(db, locg=False)
        assert (after.obsolete, after.retained, after.unverified) == (0, 2, 6)
