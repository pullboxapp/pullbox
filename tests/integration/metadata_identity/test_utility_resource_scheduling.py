"""Resource scheduling through the real queue on disposable SQLite and PostgreSQL."""

import asyncio

import pytest
from sqlalchemy import select

from pullbox.models.config import SystemConfig
from pullbox.utilities.base_executor import ItemResult, ProcessedItem
from pullbox.utilities.executors.export_library import ExportLibraryExecutor
from pullbox.utilities.executors.metadata_enrichment import EnrichmentExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.job_queue_dispatch_start import load_next_dispatch_candidate
from pullbox.utilities.models import JobState, JobType, UtilityJob

pytestmark = pytest.mark.asyncio


def queue(factory):
    manager = JobQueueManager(factory)
    manager.register_executor(JobType.METADATA_ENRICHMENT, EnrichmentExecutor)
    manager.register_executor(JobType.EXPORT_LIBRARY, ExportLibraryExecutor)
    return manager


async def submit(factory, name):
    config = {
        "name": name,
        "mode": "apply" if name == "writer" else "preview",
        "targets": [{"id": 1}, {"id": 2}] if name == "preview" else [{"id": 1}],
    }
    kind = JobType.EXPORT_LIBRARY if name == "export" else JobType.METADATA_ENRICHMENT
    async with factory.begin() as db:
        return await JobQueueManager.create_job(db, kind, name, config)


async def test_two_readers_share_capacity_and_pause_independently(identity_probe_db, monkeypatch):
    factory = identity_probe_db[1]
    manager = queue(factory)
    preview = await submit(factory, "preview")
    export = await submit(factory, "export")
    writer = await submit(factory, "writer")
    reads = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def process(self, item, config, context):
        calls.append(config["name"])
        if "export" in calls and calls.count("preview") == 2:
            reads.set()
        await release.wait()
        return ProcessedItem(item["id"], ItemResult.COMPLETED)

    monkeypatch.setattr(EnrichmentExecutor, "process_item_async", process)
    monkeypatch.setattr(ExportLibraryExecutor, "process_item_async", process)
    dispatch = asyncio.create_task(manager.dispatch_next())
    try:
        await asyncio.wait_for(reads.wait(), 3)
        async with factory.begin() as db:
            assert (await db.get(UtilityJob, writer.id)).state == JobState.QUEUED
            await manager.pause_job(db, preview.id)
    finally:
        release.set()
        await dispatch
    assert sorted(calls) == ["export", "preview", "preview", "writer"]
    async with factory() as db:
        assert (await db.get(UtilityJob, preview.id)).state == JobState.PAUSED
        assert (await db.get(UtilityJob, export.id)).state == JobState.COMPLETED
        assert (await db.get(UtilityJob, writer.id)).state == JobState.COMPLETED


async def test_new_export_can_join_a_running_preview_without_a_duplicate_claim(
    identity_probe_db, monkeypatch
):
    factory = identity_probe_db[1]
    manager = queue(factory)
    preview = await submit(factory, "first")
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def process(self, item, config, context):
        calls.append(config["name"])
        if config["name"] == "first":
            started.set()
            await release.wait()
        return ProcessedItem(item["id"], ItemResult.COMPLETED)

    monkeypatch.setattr(EnrichmentExecutor, "process_item_async", process)
    monkeypatch.setattr(ExportLibraryExecutor, "process_item_async", process)
    dispatch = asyncio.create_task(manager.dispatch_next())
    try:
        await asyncio.wait_for(started.wait(), 3)
        export = await submit(factory, "export")
        await asyncio.wait_for(manager.dispatch_next(), 3)
        async with factory() as db:
            assert (await db.get(UtilityJob, export.id)).state == JobState.COMPLETED
            assert (await db.get(UtilityJob, preview.id)).state == JobState.RUNNING
    finally:
        release.set()
        await dispatch
    assert calls == ["first", "export"]


async def test_waiting_writer_is_a_fifo_barrier_even_with_competing_dispatchers(
    identity_probe_db, monkeypatch
):
    factory = identity_probe_db[1]
    for name in ("first", "writer", "last"):
        await submit(factory, name)
    order = []
    active = set()
    overlap = []

    async def process(self, item, config, context):
        name = config["name"]
        order.append(name)
        active.add(name)
        if len(active) > 1:
            overlap.append(active.copy())
        await asyncio.sleep(0)
        active.remove(name)
        return ProcessedItem(item["id"], ItemResult.COMPLETED)

    monkeypatch.setattr(EnrichmentExecutor, "process_item_async", process)
    await asyncio.gather(*(queue(factory).dispatch_next() for _ in range(3)))
    assert order == ["first", "writer", "last"]
    assert not overlap
    async with factory() as db:
        assert (await db.scalars(select(UtilityJob.state))).all() == [JobState.COMPLETED] * 3


async def test_admission_respects_worker_budget_and_separate_provider_runner(identity_probe_db):
    factory = identity_probe_db[1]
    manager = queue(factory)
    async with factory.begin() as db:
        provider = await manager.create_job(
            db,
            JobType.SERIES_METADATA_SYNC,
            "Waiting",
            {"series_id": 1, "phase": "issues", "status_message": "Waiting for provider"},
        )
        manager.transition(provider, JobState.RUNNING)
        export = await JobQueueManager.create_job(
            db, JobType.EXPORT_LIBRARY, "Export", {"format": "csv"}
        )
        assert await load_next_dispatch_candidate(db) is export
        manager.transition(export, JobState.RUNNING)
        preview = await JobQueueManager.create_job(
            db, JobType.METADATA_ENRICHMENT, "Preview", {"mode": "preview"}
        )
        limit = await db.merge(SystemConfig(key="utility_worker_count", value="1"))
        assert await load_next_dispatch_candidate(db) is None
        limit.value = "2"
        assert await load_next_dispatch_candidate(db) is preview
        manager.transition(preview, JobState.RUNNING)
        await JobQueueManager.create_job(
            db, JobType.LIBRARY_PERMISSIONS, "Dry run", {"run_mode": "dry_run"}
        )
        assert await load_next_dispatch_candidate(db) is None
