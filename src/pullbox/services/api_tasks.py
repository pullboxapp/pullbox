"""System Tasks projections use existing schedules and never initialize a worker."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError
from pullbox.core.health_schedule import LIVE_TASKS
from pullbox.core.scheduler import get_registered_tasks, get_scheduler
from pullbox.core.scheduler_history import run_history
from pullbox.core.scheduler_stats import parse_stat_timestamp, stats_from_row
from pullbox.models.scheduler_task_stat import ScheduledTaskStat
from pullbox.schemas.api_activity import ScheduledResult
from pullbox.schemas.api_system import SystemTask, TaskSchedule
from pullbox.services.wanted_search_sweep import load_wanted_search_sweep
from pullbox.tasks.metadata_sweep_state import TASK_IDS, load_sweep


def _status(value: str | None) -> str | None:
    if value == "review":
        return "partial"
    return (
        value
        if value in ("completed", "partial", "waiting", "cancelled", "failed", "deferred")
        else None
    )


async def scheduled(db: AsyncSession) -> dict[str, SystemTask]:
    # The startup loader also prunes retired jobs and imports legacy sidecars.
    # Read only the registered rows and merge them into a detached snapshot.
    scheduler = get_scheduler()
    registered = {task.task_id for task in get_registered_tasks()}
    rows = await db.scalars(
        select(ScheduledTaskStat).where(ScheduledTaskStat.task_id.in_(registered))
    )
    saved = {row.task_id: stats_from_row(row) for row in rows}
    tasks = {}
    for row in scheduler.get_scheduled_tasks(include_schedule=True, persisted=saved):
        tid = row["task_id"]
        if tid not in registered:
            continue
        tasks[tid] = SystemTask(
            task_id=tid,
            provider=LIVE_TASKS.get(tid),
            schedule=TaskSchedule.model_validate(row["schedule"]),
            next_run_time=parse_stat_timestamp(row["next_run_time"]),
            is_running=row["is_running"],
            running_since=parse_stat_timestamp(row["running_since"]),
            is_queued=row["is_queued"],
            manual_queue_position=row["manual_queue_position"],
            overdue=row.get("overdue", False),
            last_status=_status(row["last_status"]),
            last_execution=parse_stat_timestamp(row["last_execution"]),
            last_duration_seconds=row["last_duration_seconds"],
            last_missed_at=parse_stat_timestamp(row["last_missed_at"]),
            missed_count=row["missed_count"],
            last_overlap_at=parse_stat_timestamp(row["last_overlap_at"]),
            overlap_count=row["overlap_count"],
            last_exclusive_block_at=parse_stat_timestamp(row["last_exclusive_block_at"]),
            exclusive_block_count=row["exclusive_block_count"],
            resume_at=parse_stat_timestamp(row.get("resume_at")),
        )
    return tasks


async def require_task(db: AsyncSession, task_id: str) -> SystemTask:
    row = (await scheduled(db)).get(task_id)
    if row is None:
        raise NotFoundError("Task", task_id)
    return row


async def checkpoint(db: AsyncSession, task: SystemTask) -> None:
    if task.task_id in TASK_IDS:
        state = await load_sweep(db, task.task_id)
        if not state.started_at:
            return
        task.restore_hold = state.held
        active = state.active and not state.held
        result = state.result()
        processed, total = state.checked, max(state.total, state.checked)
        if active and state.retry_at and not task.resume_at:
            task.resume_at = datetime.fromtimestamp(state.retry_at, UTC)
    elif task.task_id == "search_wanted":
        wanted = await load_wanted_search_sweep(db)
        if not wanted:
            return
        active = wanted.state in ("running", "waiting")
        result = wanted.result()
        processed, total = wanted.attempted_count, wanted.total_targets
        if active and not task.resume_at:
            task.resume_at = wanted.next_batch_at
    else:
        return
    if active:
        task.elapsed_seconds = result.duration_seconds
    elif result.completed_at:
        if (
            task.last_execution
            and result.completed_at.timestamp() < task.last_execution.timestamp()
        ):
            return
        task.last_execution = result.completed_at
        task.last_duration_seconds = result.duration_seconds
    task.last_status = _status(result.status)
    task.processed, task.total = processed, total


async def history(db: AsyncSession, task_id: str) -> list[ScheduledResult]:
    await require_task(db, task_id)
    runs = (await run_history(db, [task_id])).get(task_id, [])
    return [
        ScheduledResult(
            task_id=task_id, completed_at=run.ended, outcome=status, duration_seconds=run.duration
        )
        for run in runs
        if (status := _status(run.status)) and status != "waiting"
    ]
