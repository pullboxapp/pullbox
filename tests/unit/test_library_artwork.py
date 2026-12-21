"""The library keeps full images, never credentials, cache hits or stale ownership."""

import io
import os
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from sqlalchemy.ext.asyncio import async_sessionmaker

from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.services import cover_cache_service as cache


def jpeg(size=(640, 960)):
    buf = io.BytesIO()
    Image.new("RGB", size, "green").save(buf, "JPEG")
    return buf.getvalue()


@pytest.fixture
async def library(async_engine, tmp_path, monkeypatch):
    monkeypatch.setattr("pullbox.core.metadata_proxy._locg_enabled", True)
    factory = async_sessionmaker(async_engine, expire_on_commit=False)
    monkeypatch.setattr(
        "pullbox.services.cover_resolver.resolve_covers_dir", AsyncMock(return_value=tmp_path)
    )
    async with factory.begin() as db:
        series = Series(
            title="Absolute Superman", sort_title="absolute superman", metadata_source="locg"
        )
        db.add(series)
        await db.flush()
        series.cover_path = f"/api/v1/series/{series.id}/cover"
        issue = Issue(series_id=series.id, issue_number=1)
        db.add(issue)
        await db.flush()
        for row in [
            SeriesExternalIdentity(series_id=series.id, external_id="178013"),
            IssueExternalIdentity(issue_id=issue.id, external_id="7938850"),
        ]:
            row.identity_namespace = "locg"
            row.verification_state = "verified"
            row.evidence_kind = "provider_result"
            db.add(row)
        folder = tmp_path / str(series.id)
        folder.mkdir()
        (folder / "series.jpg").write_bytes(jpeg((156, 240)))
    return factory, series.id, issue.id, folder


async def test_preview_queue_restart_and_cache_hits(library):
    factory, sid, iid, folder = library
    from pullbox.services import library_artwork as art
    from pullbox.services.cover_url_service import build_series_cover_url

    async with factory() as db:
        original = build_series_cover_url(await db.get(Series, sid))

    source = AsyncMock(return_value=jpeg())
    worker = art.CoverQueue(factory, source)
    plan = await worker.preview(sid)
    assert [item.reason for item in plan.repairs] == ["Thumbnail only", "Missing"]
    assert not source.called
    await worker.enqueue(plan)
    await worker.enqueue(plan)
    await art.CoverQueue(factory, source).drain()
    assert not (await worker.preview(sid)).repairs
    source.assert_awaited_once_with(7938850)
    for name in ["series.jpg", "issue_001.jpg"]:
        assert (folder / name).read_bytes() == jpeg()
        assert art.cover_files.provenance(folder / name) == "locg"
        with Image.open(folder / "thumbnails" / name) as thumb:
            assert thumb.width <= 320 and thumb.height <= 480
    async with factory() as db:
        assert (await db.get(Issue, iid)).cover_path == f"/api/v1/issues/{iid}/cover"
        assert build_series_cover_url(await db.get(Series, sid)) != original


def test_cover_provenance_follows_only_the_recorded_cache_file(tmp_path):
    from pullbox.services import cover_files

    path = tmp_path / "issue_001.jpg"
    path.write_bytes(jpeg())
    assert cover_files.provenance(path) is None
    cover_files.install(path, jpeg(), cover_files.fingerprint(path), source="comic")
    assert cover_files.provenance(path) == "comic"
    path.write_bytes(jpeg((620, 950)))
    assert cover_files.provenance(path) is None
    cover_files.install(path, jpeg(), cover_files.fingerprint(path), source="gcd_api_v2")
    assert cover_files.provenance(path) == "gcd_api_v2"
    path.unlink()
    assert cover_files.provenance(path) is None


def test_cover_source_receipt_never_follows_links_or_writes_request_keys(tmp_path):
    from pullbox.services import cover_files

    path = tmp_path / "issue_001.jpg"
    path.write_bytes(jpeg())
    cover_files.record_source(path, jpeg(), "https://example.invalid/secret")
    assert list(tmp_path.iterdir()) == [path]
    unrelated = tmp_path / "other"
    unrelated.write_bytes(b"other")
    (tmp_path / ".issue_001.jpg.source").symlink_to(unrelated)
    cover_files.install(path, jpeg(), cover_files.fingerprint(path), source="comic")
    assert unrelated.read_bytes() == b"other"
    assert cover_files.provenance(path) is None


async def test_series_backfill_and_new_add_share_work(library, monkeypatch):
    from pullbox.services import library_artwork as art
    from pullbox.tasks import cover_backfill_task as backfill

    factory, sid, _, folder = library
    source = AsyncMock(return_value=jpeg())
    worker = art.CoverQueue(factory, source)
    monkeypatch.setattr(backfill, "get_session_factory", lambda: factory)
    legacy = AsyncMock()
    monkeypatch.setattr(backfill, "cache_series_cover", legacy)
    monkeypatch.setattr(backfill, "resolve_series_cover_file", AsyncMock(return_value=None))
    monkeypatch.setitem(art._queues, factory.kw["bind"], worker)
    async with factory.begin() as db:
        (await db.get(Series, sid)).cover_url = "https://invalid.example/unavailable"
    (folder / "series.jpg").unlink()
    await backfill.backfill_series_covers()
    legacy.assert_not_awaited()
    assert (await worker.status(sid))["pending"] == 1
    await worker.queue_added(sid)
    await worker.queue_added(sid)
    assert (await worker.status(sid))["pending"] == 2
    await worker.drain()
    assert (await worker.status(sid))["saved"] == 2
    source.assert_awaited_once_with(7938850)


async def test_artwork_jobs_share_controls_and_preserve_history(library):
    from sqlalchemy import select

    from pullbox.services.library_artwork import CoverQueue
    from pullbox.services.utility_operation_progress import build_utility_operation_update
    from pullbox.utilities.models import JobState, UtilityJob

    factory, sid, _, _ = library
    fetch = AsyncMock(return_value=jpeg())
    first = CoverQueue(factory, fetch)
    await first.queue_series_cover(sid)
    run = (await first.status(sid))["job_id"]
    await first.control(sid, run, "pause")
    await first.queue_added(sid)
    worker = CoverQueue(factory, fetch)
    await worker.drain()
    fetch.assert_not_awaited()
    async with factory() as db:
        job = (await db.scalars(select(UtilityJob))).one()
        assert job.id == run and job.state == JobState.PAUSED and job.total_items == 2
        activity = build_utility_operation_update(job)
        assert activity.source_label == "Artwork synchronization"
        assert activity.detail_url == f"/utilities/rebuild-cover-cache?series_id={sid}"
        assert activity.overall.unit == "images"
    await worker.control(sid, run, "resume")
    await worker.drain()
    assert (await worker.status(sid))["saved"] == 2
    async with factory() as db:
        job = await db.get(UtilityJob, run)
        assert job.state == JobState.COMPLETED and job.completed_items == 2
    fetch.assert_awaited_once()


async def test_status_waits_for_both_artwork_and_activity_to_commit(library, monkeypatch):
    import asyncio

    from pullbox.services import artwork_jobs, library_artwork
    from pullbox.utilities.models import JobState, UtilityJob

    factory, sid, _, _ = library
    worker = library_artwork.CoverQueue(factory, AsyncMock(return_value=jpeg()))
    await worker.queue_series_cover(sid)
    checked = asyncio.Event()
    release = asyncio.Event()
    publish = artwork_jobs.project_utility_operation_progress

    async def finish(db, job):
        if job.state == JobState.COMPLETED:
            checked.set()
            await release.wait()
        await publish(db, job)

    monkeypatch.setattr(artwork_jobs, "project_utility_operation_progress", finish)
    drain = asyncio.create_task(worker.drain())
    try:
        await asyncio.wait_for(checked.wait(), 3)
        read = asyncio.create_task(worker.status(sid))
        done, _ = await asyncio.wait({read}, timeout=0.1)
        assert not done, "status must not return a checkpoint before its activity commit"
    finally:
        release.set()
        await drain
    status = await read
    assert status["pending"] == 0 and status["saved"] == 1
    async with factory() as db:
        assert (await db.get(UtilityJob, status["job_id"])).state == JobState.COMPLETED


@pytest.mark.parametrize("restart", [True, False])
async def test_expired_artwork_plan_closes_only_the_old_job(library, restart):
    from datetime import UTC, datetime, timedelta

    from pullbox.services.library_artwork import CoverQueue, _work
    from pullbox.utilities.models import JobState, UtilityJob

    factory, sid, _, _ = library
    fetch = AsyncMock()
    worker = CoverQueue(factory, fetch)
    await worker.queue_series_cover(sid)
    run = (await worker.status(sid))["job_id"]
    await worker.control(sid, run, "pause")
    async with factory.begin() as db:
        entry = await db.scalar(_work(sid))
        entry.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    if restart:
        await worker.restore_jobs()
        assert not (await worker.status(sid))["pending"]
    await worker.queue_series_cover(sid)
    current = await worker.status(sid)
    assert current["job_id"] != run and current["pending"] == 1
    async with factory() as db:
        job = await db.get(UtilityJob, run)
        assert job.state == JobState.CANCELLED and "expired" in job.sync_fields["status_message"]
        assert (await db.get(UtilityJob, current["job_id"])).state == JobState.QUEUED
    fetch.assert_not_awaited()


async def test_artwork_cancel_during_fetch_does_not_affect_replacement(library):
    from pullbox.services.library_artwork import CoverQueue
    from pullbox.utilities.models import JobState, UtilityJob

    factory, sid, _, folder = library

    async def cancel(_):
        await worker.control(sid, run, "cancel")
        await worker.queue_series_cover(sid)
        new_run = (await worker.status(sid))["job_id"]
        await worker.control(sid, new_run, "pause")
        return jpeg()

    worker = CoverQueue(factory, cancel)
    await worker.queue_series_cover(sid)
    run = (await worker.status(sid))["job_id"]
    await worker.drain()
    with pytest.raises(ValueError):
        await worker.control(sid, run, "cancel")
    state = await worker.status(sid)
    assert state["job_id"] != run and state["paused"] and state["pending"] == 1
    assert (folder / "series.jpg").read_bytes() == jpeg((156, 240))
    async with factory() as db:
        assert (await db.get(UtilityJob, run)).state == JobState.CANCELLED


async def test_enlarging_second_issue_only_fills_that_issue(library):
    from pullbox.services.library_artwork import CoverQueue

    factory, sid, _, folder = library
    async with factory.begin() as db:
        issue = Issue(series_id=sid, issue_number=2, metadata_source="locg")
        db.add(issue)
        await db.flush()
        db.add(
            IssueExternalIdentity(
                issue_id=issue.id,
                identity_namespace="locg",
                external_id="7938851",
                verification_state="verified",
                evidence_kind="provider_result",
            )
        )
    source = AsyncMock(return_value=jpeg())
    worker = CoverQueue(factory, source)
    worker.start()
    try:
        assert await worker.ensure(sid, issue.id)
    finally:
        await worker.close()
    source.assert_awaited_once_with(7938851)
    assert (folder / "series.jpg").read_bytes() == jpeg((156, 240))
    assert not (folder / "issue_001.jpg").exists()
    assert (folder / "issue_002.jpg").read_bytes() == jpeg()


async def test_failed_enlargement_does_not_serve_old_thumbnail_as_full(library, monkeypatch):
    from pullbox.api.v1.covers import get_series_cover
    from pullbox.services.library_artwork import CoverQueue

    factory, sid, _, folder = library
    monkeypatch.setattr(
        "pullbox.services.cover_cache_service.resolve_covers_dir",
        AsyncMock(return_value=folder.parent),
    )
    worker = CoverQueue(factory, AsyncMock(return_value=None))
    monkeypatch.setattr(worker, "ensure", AsyncMock(return_value=False))
    worker.start()
    try:
        async with factory() as db:
            result = await get_series_cover(sid, object(), db, full=True)
            assert result.status_code == 404
            assert result.headers["cache-control"] == "no-store"
            small = await get_series_cover(sid, object(), db, thumbnail=True)
            assert small.status_code == 200
            worker.ensure.assert_awaited_once_with(sid, 0)
    finally:
        await worker.close()
    assert (folder / "series.jpg").read_bytes() == jpeg((156, 240))


async def test_cancel_during_fetch_preserves_original(library):
    from pullbox.services.library_artwork import CoverQueue

    factory, sid, _, folder = library

    async def cancel(cover_id):
        await worker.cancel(sid)
        return jpeg()

    worker = CoverQueue(factory, cancel)
    await worker.enqueue(await worker.preview(sid))
    await worker.drain()
    assert (await worker.status(sid))["cancelled"]
    assert (folder / "series.jpg").read_bytes() == jpeg((156, 240))
    assert not (folder / "issue_001.jpg").exists()


async def test_failed_rebuild_preserves_thumbnail_and_does_not_retry_on_view(library):
    from pullbox.services.library_artwork import CoverQueue

    factory, sid, iid, folder = library
    source = AsyncMock(return_value=None)
    worker = CoverQueue(factory, source)
    await worker.enqueue(await worker.preview(sid))
    await worker.drain()
    assert (await worker.status(sid))["skipped"] == 2
    assert (folder / "series.jpg").read_bytes() == jpeg((156, 240))
    assert not await worker.ensure(sid, iid)
    assert not (await worker.status(sid))["pending"]


async def test_search_cache_reused_after_restart_but_expires_after_30_days(tmp_path):
    from pullbox.providers.metadata.search_thumbnail import ThumbnailCache

    data = jpeg((156, 240))
    fetch = AsyncMock(return_value=data)
    key = ("locg", 5, "medium")
    assert await ThumbnailCache(tmp_path).get(key, fetch) == data
    path = next(tmp_path.rglob("*.jpg"))
    now = path.stat().st_mtime
    for age in (29, 31):
        stamp = now - age * 86400
        os.utime(path, (stamp, stamp))
        assert await ThumbnailCache(tmp_path).get(key, fetch) == data
        assert fetch.await_count == (1 if age == 29 else 2)


def test_artwork_priority_excludes_disabled_and_keeps_local_file_first():
    from pullbox.core.metadata_identity import MetadataSource
    from pullbox.schemas.metadata_sources import LocgPriority, MetadataDomain
    from pullbox.services.cover_sources import Choice, ordered
    from pullbox.services.metadata_sources import default_policy

    def policy(source, priority, art, enabled=True):
        return default_policy(source).model_copy(
            update={
                "enabled": enabled,
                "priority": priority,
                "domain_priorities": {MetadataDomain.ARTWORK: art},
            }
        )

    policies = [
        policy(MetadataSource.COMICVINE_API, 1, 2),
        policy(MetadataSource.METRON_API, 2, 1),
        policy(MetadataSource.GCD_API_V2, 3, 3, enabled=False),
    ]
    candidates = [
        Choice(s, "12") for s in ("locg", "comicvine_api", "gcd_api_v2", "metron_api", "comic")
    ]
    assert [c.provider for c in ordered(candidates, policies)] == [
        "comic",
        "metron_api",
        "comicvine_api",
        "locg",
    ]
    for p in policies:
        p.locg_priority = LocgPriority(priority=50, domain_priorities={MetadataDomain.ARTWORK: 0})
    assert [c.provider for c in ordered(candidates, policies)] == [
        "comic",
        "locg",
        "metron_api",
        "comicvine_api",
    ]


async def test_unlinked_or_changed_record_cannot_publish(library):
    factory, sid, _, folder = library
    from pullbox.services import library_artwork as art

    async def replace(cover_id):
        async with factory.begin() as db:
            from sqlalchemy import delete

            await db.execute(delete(IssueExternalIdentity))
        return jpeg()

    worker = art.CoverQueue(factory, replace)
    await worker.enqueue(await worker.preview(sid))
    await worker.drain()
    assert not (folder / "issue_001.jpg").exists()
    assert (folder / "series.jpg").read_bytes() == jpeg((156, 240))


async def test_manual_artwork_and_symlinks_are_not_replaced(library, tmp_path):
    factory, sid, _, folder = library
    from pullbox.services import library_artwork as art

    manual = tmp_path / "manual"
    manual.mkdir()
    (manual / "cover.jpg").write_bytes(jpeg((120, 200)))
    (folder / "issue_001.jpg").symlink_to(manual / "cover.jpg")
    async with factory.begin() as db:
        (await db.get(Series, sid)).path = str(manual)
    worker = art.CoverQueue(factory, AsyncMock())
    assert not (await worker.preview(sid)).repairs
    assert (manual / "cover.jpg").read_bytes() == jpeg((120, 200))


async def test_grid_and_full_url_are_distinct():
    from pullbox.services.cover_url_service import build_series_cover_url

    series = Series(id=5, title="Book", sort_title="book", cover_path="/api/v1/series/5/cover")
    full = build_series_cover_url(series)
    assert full
    assert hasattr(cache, "thumbnail_url")
    assert cache.thumbnail_url(full) == full + "&thumbnail=1"
    assert cache.thumbnail_url("https://invalid.example/a") == "https://invalid.example/a"
