"""Scheduled sweep restart, projection and operator navigation on disposable databases."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from sqlalchemy import func, select

from pullbox.core.scheduler import PullboxScheduler, TaskStats
from pullbox.core.scheduler_stats_persistence import upsert_task_stat_row
from pullbox.models.operation_progress import OperationProgress
from pullbox.services.operation_activity import acknowledge_operation, list_operation_activity
from pullbox.services.restore_holds import _hold_continuations
from pullbox.services.scheduled_task_details import add_task_details
from pullbox.services.wanted_search_sweep import WantedSearchSweepState, save_wanted_search_sweep
from pullbox.tasks import metadata_sweep_state as meta
from pullbox.ui.utilities_routes import load_utility_history_context, load_utility_queue_snapshot
from pullbox.utilities.models import UtilityJob


def test_interval_recovery_anchors_only_health_jobs():
    now = datetime.now(UTC)
    scheduler = PullboxScheduler()
    for task in (
        "run_indexer_health_checks",
        "run_comicvine_health_check",
        "run_database_health_check",
        "search_wanted",
        "run_backups",
    ):
        scheduler.add_job(MagicMock(), "interval", task_id=task, hours=8)
        hours = 3 if task == "run_indexer_health_checks" else 37
        scheduler._task_stats[task].last_execution = (now - timedelta(hours=hours)).isoformat()
    scheduler.restore_health_schedule(now=now)
    jobs = {job.id: getattr(job, "next_run_time", None) for job in scheduler._scheduler.get_jobs()}
    assert jobs["run_indexer_health_checks"] == now + timedelta(hours=5)
    assert jobs["run_comicvine_health_check"] == now + timedelta(hours=3)
    assert now < jobs["run_database_health_check"] <= now + timedelta(minutes=2)
    assert not jobs["search_wanted"] and not jobs["run_backups"]
    views = {t["task_id"]: t for t in scheduler.get_scheduled_tasks()}
    assert views["run_comicvine_health_check"]["overdue"] is True
    assert not views["run_indexer_health_checks"].get("overdue")


@pytest.mark.parametrize("task_id", meta.TASK_IDS)
async def test_sweep_lifecycle_and_restart(identity_probe_db, monkeypatch, task_id):
    _, factory, _ = identity_probe_db
    now = datetime.now(UTC)
    start = now - timedelta(minutes=10)
    state = meta.MetadataSweep(
        active=True, started_at=start.timestamp(), total=5, checked=2, upper_bound=30, cursor=12
    )
    monkeypatch.setattr("pullbox.database.get_session_factory", lambda: factory)
    scheduler = MagicMock()
    monkeypatch.setattr(meta, "get_scheduler", lambda: scheduler)
    async with factory.begin() as db:
        await meta.save_sweep(db, task_id, state)
        assert (await list_operation_activity(db)).spinner_count == 1
        assert await db.scalar(select(func.count(UtilityJob.id))) == 0
    async with factory() as db:
        state.checked = 3
        await meta.save_sweep(db, task_id, state)
        await db.rollback()
    await meta.recover_metadata_sweep_schedules()
    async with factory.begin() as db:
        state = await meta.load_sweep(db, task_id)
        assert state.cursor == 12 and state.checked == 2
        jobs, stats = await load_utility_queue_snapshot(db)
        assert stats["running"] == len(jobs) == 1
        assert jobs[0]["controls"] == [] and jobs[0]["processed_items"] == 2
        assert jobs[0]["task_id"] == task_id and jobs[0]["resume_at"]
        assert (await list_operation_activity(db)).spinner_count == 0
        state.retry_at = (now + timedelta(hours=2)).timestamp()
        state.wait_reason = "Waiting for provider retry"
        await meta.save_sweep(db, task_id, state)
        await upsert_task_stat_row(
            db, task_id, TaskStats(last_execution=now.isoformat(), last_status="cancelled")
        )
    scheduler.reset_mock()
    await meta.recover_metadata_sweep_schedules()
    assert scheduler.schedule_task_continuation.call_count == 1
    assert (
        scheduler.schedule_task_continuation.call_args.kwargs["run_at"].timestamp()
        == state.retry_at
    )
    async with factory.begin() as db:
        active = await list_operation_activity(db)
        assert active.active_count == 1 and active.spinner_count == 0
        assert active.operations[0].detail_url == f"/system?tab=tasks#task-{task_id}"
        assert (
            active.operations[0].detail_snapshot["resume_at"]
            == (now + timedelta(hours=2)).isoformat()
        )
        task = {"task_id": task_id, "last_status": "cancelled"}
        await add_task_details(db, [task])
        assert task["last_status"] == "waiting" and not task.get("recent_runs")
        state.active, state.ended_at, state.checked = False, now.timestamp(), 5
        state.record([meta.SweepException(22, "Review the series.")])
        await meta.save_sweep(db, task_id, state)
    async with factory.begin() as db:
        # The scheduler's ordinary statistics write must not duplicate the checkpoint.
        result = state.result()
        await upsert_task_stat_row(
            db,
            task_id,
            TaskStats(
                last_execution=result.completed_at.isoformat(),
                last_status=result.status,
                summary=result.summary,
                last_duration_seconds=result.duration_seconds,
            ),
        )
        jobs, stats = await load_utility_queue_snapshot(db)
        assert stats["running"] == 0 and not jobs
        history = await load_utility_history_context(db)
        runs = history["scheduled_runs"]
        assert len(runs) == 1 and runs[0]["status"] == "partial"
        assert not history["clearable_jobs_total"]
        op = (await list_operation_activity(db)).operations[0]
        assert op.attention_required
        await acknowledge_operation(db, op.id)
    await meta.recover_metadata_sweep_schedules()
    async with factory() as db:
        assert (await list_operation_activity(db)).total_count == 0
        assert len((await load_utility_history_context(db))["scheduled_runs"]) == 1


async def test_restore_does_not_replay_scheduled_queue(identity_probe_db, monkeypatch):
    _, factory, _ = identity_probe_db
    now = datetime.now(UTC)
    scheduler = MagicMock()
    monkeypatch.setattr("pullbox.database.get_session_factory", lambda: factory)
    monkeypatch.setattr(meta, "get_scheduler", lambda: scheduler)
    async with factory.begin() as db:
        await meta.save_sweep(
            db,
            "sync_new_issues",
            meta.MetadataSweep(active=True, started_at=now.timestamp(), total=3),
        )
        await save_wanted_search_sweep(
            db, WantedSearchSweepState("running", "scheduled", now, 2, [10, 12])
        )
        assert len((await load_utility_queue_snapshot(db))[0]) == 2
        assert await _hold_continuations(db) == 2
    await meta.recover_metadata_sweep_schedules()
    scheduler.schedule_task_continuation.assert_not_called()
    async with factory() as db:
        assert not (await load_utility_queue_snapshot(db))[0]
        assert (await list_operation_activity(db)).spinner_count == 0
        assert await db.scalar(select(func.count(OperationProgress.id))) == 2
        assert not (await load_utility_history_context(db))["scheduled_runs"]


@pytest.mark.parametrize("total", [2, 3])
async def test_restart_after_final_search_checkpoint_never_repeats_dispatch(
    identity_probe_db, monkeypatch, total
):
    from pullbox.services.wanted_search_sweep import load_wanted_search_sweep
    from pullbox.tasks import search_task

    _, factory, _ = identity_probe_db
    scheduler = MagicMock()
    monkeypatch.setattr(search_task, "get_session_factory", lambda: factory)
    monkeypatch.setattr(search_task, "get_scheduler", lambda: scheduler)
    runtime = MagicMock(side_effect=AssertionError("No provider runtime during recovery"))
    monkeypatch.setattr(search_task, "_build_task_search_runtime", runtime)
    now = datetime.now(UTC)
    async with factory.begin() as db:
        await save_wanted_search_sweep(
            db,
            WantedSearchSweepState(
                "running",
                "scheduled",
                now - timedelta(minutes=12),
                total,
                [],
                attempted_count=2,
                searched_count=2,
                sent_count=1,
                failed_count=1,
            ),
        )
    for _ in range(2):
        assert not await search_task.recover_wanted_search_sweep_schedule()
    runtime.assert_not_called()
    scheduler.schedule_task_continuation.assert_not_called()
    async with factory() as db:
        saved = await load_wanted_search_sweep(db)
        assert saved.state == ("completed" if total == 2 else "failed")
        assert saved.sent_count == 1 and saved.failed_count == 1
        assert not (await load_utility_queue_snapshot(db))[0]
        runs = (await load_utility_history_context(db))["scheduled_runs"]
        assert len(runs) == 1 and runs[0]["status"] == ("partial" if total == 2 else "failed")


async def test_restart_keeps_wanted_deadline_and_pending_ids(identity_probe_db, monkeypatch):
    from pullbox.services.wanted_search_sweep import load_wanted_search_sweep
    from pullbox.tasks import search_task

    _, factory, _ = identity_probe_db
    scheduler = MagicMock()
    monkeypatch.setattr(search_task, "get_session_factory", lambda: factory)
    monkeypatch.setattr(search_task, "get_scheduler", lambda: scheduler)
    now = datetime.now(UTC)
    deadline = now + timedelta(minutes=35)
    async with factory.begin() as db:
        await save_wanted_search_sweep(
            db,
            WantedSearchSweepState(
                "waiting",
                "scheduled",
                now,
                2,
                [44],
                attempted_count=1,
                sent_count=1,
                next_batch_at=deadline,
            ),
        )
    assert await search_task.recover_wanted_search_sweep_schedule()
    assert scheduler.schedule_task_continuation.call_args.kwargs["run_at"] == deadline
    async with factory() as db:
        assert (await load_wanted_search_sweep(db)).pending_issue_ids == [44]
        assert (await list_operation_activity(db)).spinner_count == 0
        assert not (await load_utility_history_context(db))["scheduled_runs"]
