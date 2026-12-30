"""Small, bounded run summaries. Never persist raw exceptions or provider payloads."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from sqlalchemy import select

from pullbox.models.config import SystemConfig

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.scheduler_stats import TaskStats


class TaskRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ended: datetime
    duration: float | None
    status: str = Field(max_length=32)
    summary: str = Field(max_length=400)


_RUNS = TypeAdapter(list[TaskRun])
_KEY = "scheduler.history."
_LIMIT = 8


def _read(value: str) -> list[TaskRun]:
    try:
        return _RUNS.validate_json(value)[:_LIMIT]
    except ValueError:
        return []


async def save_run(db: AsyncSession, task_id: str, stats: TaskStats) -> None:
    # Use the scheduler's existing persistence throttle and transaction. A continuation,
    # overlap or missed trigger must not masquerade as another completed run.
    if not stats.last_execution or not stats.last_status or stats.last_status == "waiting":
        return
    if stats.last_status in {"cancelled", "failed", "deferred"}:
        from pullbox.models.operation_progress import OperationProgress, OperationProgressState

        # Stopping a worker between checkpoints does not finish the logical sweep.
        if await db.scalar(
            select(OperationProgress.id).where(
                OperationProgress.group_key == "scheduled_sweep",
                OperationProgress.operation_key == f"scheduled:{task_id}",
                OperationProgress.state.in_(
                    (OperationProgressState.RUNNING, OperationProgressState.RETRYING)
                ),
            )
        ):
            return
    key = _KEY + task_id
    try:
        ended = datetime.fromisoformat(stats.last_execution)
    except ValueError:
        return
    row = await db.get(SystemConfig, key)
    recent = _read(row.value) if row else []
    if recent and recent[0].ended == ended:
        return
    recent.insert(
        0,
        TaskRun(
            ended=ended,
            duration=stats.last_duration_seconds,
            status=stats.last_status,
            summary=stats.summary[:400],
        ),
    )
    value = _RUNS.dump_json(recent[:_LIMIT]).decode()
    if row is None:
        db.add(SystemConfig(key=key, value=value, value_type="string"))
    else:
        row.value = value


async def run_history(db: AsyncSession, ids: list[str]) -> dict[str, list[TaskRun]]:
    rows = await db.execute(
        select(SystemConfig.key, SystemConfig.value).where(
            SystemConfig.key.in_([_KEY + tid for tid in ids])
        )
    )
    return {key.removeprefix(_KEY): _read(value) for key, value in rows}
