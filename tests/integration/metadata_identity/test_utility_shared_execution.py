"""Shared dispatch boundaries exercised through the real queue on disposable databases."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, select, update

from pullbox.models.operation_progress import OperationProgress
from pullbox.services.operation_progress import publish_operation_progress
from pullbox.services.utility_operation_progress import build_utility_operation_update
from pullbox.utilities.base_executor import ItemResult, ProcessedItem
from pullbox.utilities.executors.metadata_enrichment import EnrichmentExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.job_queue_item_preparation import prepare_dispatch_items
from pullbox.utilities.job_queue_worker_runtime import build_worker_runtime
from pullbox.utilities.job_responses import active_queue
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem

pytestmark = pytest.mark.asyncio


@pytest.fixture
def session_factory(identity_probe_db):
    return identity_probe_db[1]


def preview(count=7):
    return {"mode": "preview", "targets": [{"id": n} for n in range(count)]}


async def test_large_prepared_plan_uses_bounded_windows_and_never_reloads_receipts(session_factory):
    manager = JobQueueManager(session_factory)
    config = preview(417)
    async with session_factory.begin() as db:
        job = await manager.create_job(db, JobType.METADATA_ENRICHMENT, "Preview", config)
        manager.transition(job, JobState.RUNNING)
    seen = []

    def on_load(item, context):
        seen.append(item.item_index)

    event.listen(UtilityJobItem, "load", on_load)
    try:
        for attempt in range(2):
            seen.clear()
            page = await prepare_dispatch_items(
                session_factory, job_id=job.id, executor=EnrichmentExecutor(), config=config
            )
            assert page is not None
            start = 0 if not attempt else 400
            assert 0 < len(seen) <= 128
            assert seen == list(range(start, start + len(seen)))
            assert [item.item_index for item in page.pending_items] == seen
            sizes = [len(window) async for window in page.windows(session_factory, job.id)]
            assert sizes == ([128, 128, 128, 33] if not attempt else [17])
            assert seen == list(range(start, 417))
            async with session_factory.begin() as db:
                current = await db.get(UtilityJob, job.id)
                assert current.total_items == 417
                if not attempt:
                    await db.execute(
                        update(UtilityJobItem)
                        .where(UtilityJobItem.job_id == job.id, UtilityJobItem.item_index < 400)
                        .values(state=ItemState.COMPLETED, after_state='{"receipt":true}')
                    )
    finally:
        event.remove(UtilityJobItem, "load", on_load)


@pytest.mark.parametrize(
    "extra",
    [
        {"mode": "apply"},
        {"online_source": "metron_api"},
        {"character_profiles": True},
        {"creator_profiles": True},
        {"creator_credits": True},
        {"character_appearances": True},
    ],
)
async def test_only_independent_local_previews_opt_in_to_concurrency(extra):
    def width(config, workers=4):
        return build_worker_runtime(
            executor=EnrichmentExecutor(),
            config=config,
            job_context={},
            worker_count=workers,
            worker_pool_factory=lambda **kwargs: None,
        ).batch_size

    assert width(preview() | extra) == 1
    assert width(preview(), 1) == 1
    assert width(preview(), 50) == 2


@pytest.mark.parametrize("action", ["pause", "cancel"])
async def test_parallel_preview_drains_only_current_pair_then_resumes_in_order(
    session_factory, monkeypatch, action
):
    manager = JobQueueManager(session_factory)
    manager.register_executor(JobType.METADATA_ENRICHMENT, EnrichmentExecutor)
    async with session_factory.begin() as db:
        job = await manager.create_job(db, JobType.METADATA_ENRICHMENT, "Preview", preview())
    started = []
    both_started = asyncio.Event()
    release = asyncio.Event()

    async def read(self, item, config, context):
        started.append(item["index"])
        if len(started) == 2:
            both_started.set()
        if item["index"] == 0:
            await release.wait()
        return ProcessedItem(item["id"], ItemResult.COMPLETED, after_state={"n": item["index"]})

    monkeypatch.setattr(EnrichmentExecutor, "process_item_async", read)
    dispatch = asyncio.create_task(manager.dispatch_next())
    try:
        await asyncio.wait_for(both_started.wait(), 3)
        async with session_factory.begin() as db:
            if action == "pause":
                await manager.pause_job(db, job.id)
            else:
                await manager.cancel_job(db, job.id)
    finally:
        release.set()
        await dispatch
    assert started == [0, 1]
    async with session_factory.begin() as db:
        saved = await db.get(UtilityJob, job.id)
        assert saved.completed_items == 2
        if action == "cancel":
            assert saved.state == JobState.CANCELLED
            return
        assert saved.state == JobState.PAUSED
        await manager.resume_job(db, job.id)
    await manager.dispatch_next()
    assert started == list(range(7))
    async with session_factory() as db:
        saved = await db.get(UtilityJob, job.id)
        assert saved.completed_items == saved.total_items == 7
        assert saved.state == JobState.COMPLETED


async def test_failure_during_plan_generation_does_not_leave_a_partial_checkpoint(
    session_factory, monkeypatch
):
    async def broken(self, config, job_context):
        def generate():
            for i in range(130):
                yield {"operation": "preview", "index": i}
            raise ValueError("invalid final entry")

        return generate()

    monkeypatch.setattr(EnrichmentExecutor, "generate_items", broken)
    manager = JobQueueManager(session_factory)
    manager.register_executor(JobType.METADATA_ENRICHMENT, EnrichmentExecutor)
    async with session_factory.begin() as db:
        job = await manager.create_job(db, JobType.METADATA_ENRICHMENT, "Preview", preview(131))
    await manager.dispatch_next()
    async with session_factory() as db:
        saved = await db.get(UtilityJob, job.id)
        assert saved.state == JobState.FAILED
        assert "invalid final entry" in saved.error_message
        assert (
            await db.scalar(select(UtilityJobItem.id).where(UtilityJobItem.job_id == job.id))
            is None
        )


async def test_preview_read_failure_does_not_drop_another_result(session_factory, monkeypatch):
    async def read(self, item, config, context):
        if item["index"] == 0:
            raise ValueError("private preview data")
        return ProcessedItem(item["id"], ItemResult.COMPLETED, after_state={"ok": True})

    monkeypatch.setattr(EnrichmentExecutor, "process_item_async", read)
    manager = JobQueueManager(session_factory)
    manager.register_executor(JobType.METADATA_ENRICHMENT, EnrichmentExecutor)
    async with session_factory.begin() as db:
        job = await manager.create_job(db, JobType.METADATA_ENRICHMENT, "Preview", preview(2))
    await manager.dispatch_next()
    async with session_factory() as db:
        saved = await db.get(UtilityJob, job.id)
        assert (saved.failed_items, saved.completed_items) == (1, 1)
        error = await db.scalar(
            select(UtilityJobItem.error_message).where(
                UtilityJobItem.job_id == job.id, UtilityJobItem.item_index == 0
            )
        )
        assert "ValueError" in error and "private preview" not in error


async def test_restart_does_not_add_downtime_to_the_clock(session_factory):
    manager = JobQueueManager(session_factory)
    async with session_factory.begin() as db:
        job = await manager.create_job(db, JobType.MASS_RENAME, "Rename", {})
        manager.transition(job, JobState.RUNNING)
        start = datetime.now(UTC) - timedelta(hours=1)
        job.started_at = start.isoformat()
        op = (await publish_operation_progress(db, build_utility_operation_update(job))).operation
        op.last_event_at = start + timedelta(seconds=5)
        op.detail_snapshot = {**op.detail_snapshot, "elapsed_ms": 5000}
    async with session_factory.begin() as db:
        assert await manager.recover_interrupted_jobs(db) == 1
    async with session_factory() as db:
        row = (await active_queue(db)).jobs[0]
        assert row.state == JobState.PAUSED
        assert row.elapsed_seconds == 5 and row.eta_seconds is None


async def test_paused_time_is_not_work_time_or_eta(session_factory):
    start = datetime.now(UTC) - timedelta(seconds=110)
    async with session_factory.begin() as db:
        job = await JobQueueManager.create_job(db, JobType.MASS_RENAME, "Rename", {})
        job.total_items = 12
        await db.execute(
            update(OperationProgress)
            .where(OperationProgress.operation_key == job.id)
            .values(last_event_at=start)
        )
        for state, seconds, count in [
            (JobState.RUNNING, 0, 0),
            (JobState.PAUSED, 6, 2),
            (JobState.QUEUED, 103, 2),
            (JobState.RUNNING, 104, 2),
            (JobState.RUNNING, 110, 4),
        ]:
            job.state, job.completed_items = state, count
            event_at = start + timedelta(seconds=seconds)
            if state == JobState.RUNNING and count != 4:
                job.started_at = event_at.isoformat()
            snapshot = replace(build_utility_operation_update(job), event_at=event_at)
            result = await publish_operation_progress(db, snapshot)
            assert result.accepted
            op = result.operation
            if state == JobState.PAUSED:
                assert op.eta_seconds is None
                assert op.detail_snapshot["elapsed_ms"] == 6000
        assert op.detail_snapshot["elapsed_ms"] == 12000
        assert op.eta_seconds == 24
    async with session_factory() as db:
        row = (await active_queue(db)).jobs[0]
        assert row.elapsed_seconds == pytest.approx(12, abs=2)
        assert row.eta_seconds == 24
