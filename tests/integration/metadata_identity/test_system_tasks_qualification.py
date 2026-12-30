"""Exercise the System task registry and sweep projections without external work."""

import asyncio
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from pullbox.api.v1 import system
from pullbox.core import scheduler as core
from pullbox.core.scheduler import PullboxScheduler, TaskExecutionResult
from pullbox.core.scheduler_stats import TaskStats
from pullbox.core.scheduler_stats_persistence import upsert_task_stat_row
from pullbox.models.scheduler_task_stat import ScheduledTaskStat
from pullbox.services.operation_activity import list_operation_activity
from pullbox.services.scheduled_activity import SWEEPS
from pullbox.services.wanted_search_sweep import WantedSearchSweepState, save_wanted_search_sweep
from pullbox.tasks import backup_task, search_task
from pullbox.tasks import metadata_sweep_state as meta
from pullbox.ui.utilities_routes import load_utility_history_context, load_utility_queue_snapshot
from pullbox.utilities.models import UtilityJob


@pytest.fixture
def registry(identity_probe_db, monkeypatch, tmp_path):
    engine, factory, _ = identity_probe_db
    path = tmp_path / "identity.db" if engine.dialect.name == "sqlite" else None
    monkeypatch.setattr(backup_task, "_resolve_db_path", lambda: path)
    monkeypatch.setattr(system, "_resolve_db_path", lambda: path)
    monkeypatch.setattr("pullbox.database.get_session_factory", lambda: factory)
    monkeypatch.setattr(search_task, "get_session_factory", lambda: factory)
    monkeypatch.setattr(PullboxScheduler, "_get_legacy_task_stats_sidecar_path", lambda self: None)
    for module in (core, system):
        monkeypatch.setattr(
            module, "has_active_import_scheduler_protection", AsyncMock(return_value=False)
        )

    # Keep trigger, availability and exclusivity policies, replacing only the work itself.
    tasks = [
        replace(t, func=AsyncMock(return_value=TaskExecutionResult("completed", t.display_name)))
        for t in core.get_registered_tasks()
    ]
    monkeypatch.setattr(core, "_task_registry", tasks)

    def new_scheduler(overrides=None):
        scheduler = PullboxScheduler()
        scheduler.register_tasks(overrides)
        for module in (core, meta, search_task):
            monkeypatch.setattr(module, "get_scheduler", lambda: scheduler)
        return scheduler

    return factory, tasks, new_scheduler


async def test_manual_registry_admission_persistence_and_restart(registry):
    factory, tasks, new_scheduler = registry
    scheduler = new_scheduler()
    enabled = {t.task_id: t for t in tasks if not t.available or t.available()}
    assert len(tasks) == len({t.task_id for t in tasks})
    assert enabled.keys() >= SWEEPS.keys()
    assert len(scheduler.get_scheduled_tasks()) == len(enabled)
    system.has_active_import_scheduler_protection.return_value = True
    with pytest.raises(HTTPException) as blocked:
        await system.run_task("refresh_metadata", None)
    assert blocked.value.status_code == 409
    assert not any(t["is_queued"] for t in scheduler.get_scheduled_tasks())
    system.has_active_import_scheduler_protection.return_value = False

    for tid in enabled:
        assert (await system.run_task(tid, None))["status"] == "queued"
        assert (await system.run_task(tid, None))["status"] == "already_queued"
    rows = scheduler.get_scheduled_tasks()
    assert sorted(row["manual_queue_position"] for row in rows) == list(range(1, len(rows) + 1))
    await asyncio.wait_for(scheduler._manual_worker, timeout=30)
    for task in tasks:
        assert task.func.await_count == int(task.task_id in enabled)

    new_scheduler()
    async with factory() as db:
        rows = (await system.list_tasks(None, db))["scheduled"]
        assert {row["task_id"] for row in rows} == enabled.keys()
        assert await db.scalar(select(func.count(ScheduledTaskStat.task_id))) == len(enabled)
        for row in rows:
            assert not row["is_running"] and not row["is_queued"]
            assert row["last_status"] == "completed"
            assert row["summary"] == enabled[row["task_id"]].display_name
            [run] = row["recent_runs"]
            assert run["summary"] == row["summary"]
        history = await load_utility_history_context(db)
        assert Counter(r["name"] for r in history["scheduled_runs"]) == Counter(SWEEPS.values())
        assert not history["clearable_jobs_total"]
        assert not (await load_utility_queue_snapshot(db))[0]
        assert await db.scalar(select(func.count(UtilityJob.id))) == 0


async def test_three_waits_restore_once_without_replaying_or_spinning(registry):
    factory, tasks, new_scheduler = registry
    now = datetime.now(UTC)
    resume = now + timedelta(hours=2)
    async with factory.begin() as db:
        for tid in meta.TASK_IDS:
            await meta.save_sweep(
                db,
                tid,
                meta.MetadataSweep(
                    active=True,
                    cursor=21,
                    upper_bound=25,
                    total=3,
                    checked=1,
                    started_at=now.timestamp(),
                    retry_at=resume.timestamp(),
                    wait_reason="Waiting for provider retry",
                ),
            )
        await save_wanted_search_sweep(
            db,
            WantedSearchSweepState(
                "waiting", "scheduled", now, 3, [22, 25], attempted_count=1, next_batch_at=resume
            ),
        )

    scheduler = new_scheduler()
    scheduler._scheduler.start(paused=True)
    try:
        for _ in range(2):
            await meta.recover_metadata_sweep_schedules()
            assert await search_task.recover_wanted_search_sweep_schedule()
        async with factory() as db:
            rows = (await system.list_tasks(None, db))["scheduled"]
            assert len(rows) == len(scheduler.get_jobs())
            assert len(scheduler._scheduler.get_jobs()) == len(rows) + len(SWEEPS)
            assert {
                r["task_id"]: r["resume_at"] for r in rows if "resume_at" in r
            } == dict.fromkeys(SWEEPS, resume.isoformat())
            assert {r["task_id"] for r in rows if r["last_status"] == "waiting"} == SWEEPS.keys()
            queue, counts = await load_utility_queue_snapshot(db)
            assert len(queue) == counts["running"] == len(SWEEPS)
            assert {item["task_id"] for item in queue} == SWEEPS.keys()
            assert all(not item["controls"] and item["processed_items"] == 1 for item in queue)
            activity = await list_operation_activity(db)
            assert activity.active_count == 3 and activity.spinner_count == 0
            assert not (await load_utility_history_context(db))["scheduled_runs"]
        for task in tasks:
            task.func.assert_not_awaited()
    finally:
        scheduler.shutdown(wait=False)


async def test_health_restart_keeps_external_slots_and_staggers_local_checks(registry):
    factory, tasks, new_scheduler = registry
    local = {
        "run_metadata_health_check",
        "run_scheduler_health_check",
        "run_database_health_check",
        "run_filesystem_health_check",
        "run_system_health_check",
    }
    external = {
        "run_comicvine_health_check",
        "run_metron_health_check",
        "run_gcd_api_health_check",
        "run_locg_health_check",
        "run_locg_artwork_health_check",
        "run_indexer_health_checks",
        "run_download_client_health_checks",
    }
    now = datetime.now(UTC).replace(microsecond=0)
    last = now - timedelta(hours=13)
    async with factory.begin() as db:
        for tid in local | external | SWEEPS.keys():
            await upsert_task_stat_row(
                db, tid, TaskStats(last_execution=last.isoformat(), last_status="completed")
            )
    for start in (now, now + timedelta(minutes=3)):
        scheduler = new_scheduler({tid: {"hours": 6} for tid in external})
        await scheduler.load_persisted_stats()
        scheduler.restore_health_schedule(now=start)
        rows = scheduler.get_scheduled_tasks()
        assert {r["task_id"] for r in rows if r.get("overdue")} == local | external
        due = {
            r["task_id"]: datetime.fromisoformat(r["next_run_time"])
            for r in rows
            if r["next_run_time"]
        }
        assert due.keys() == local | external
        from pullbox.core.health_schedule import LIVE_TASKS

        slot = now + timedelta(hours=5)
        assert {due[tid] for tid in external - LIVE_TASKS.keys()} == {slot}
        assert [due[tid] for tid in LIVE_TASKS] == [
            slot + timedelta(minutes=i) for i in range(len(LIVE_TASKS))
        ]
        local_slots = {due[tid] for tid in local}
        assert len(local_slots) == len(local)
        assert all(start < slot <= start + timedelta(minutes=2) for slot in local_slots)
    for task in tasks:
        task.func.assert_not_awaited()
