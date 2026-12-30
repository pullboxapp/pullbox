"""Durable, bounded nightly metadata sweep checkpoints (no schema migration)."""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from pydantic import TypeAdapter
from sqlalchemy import func, select

from pullbox.core.scheduler import TaskExecutionResult, get_scheduler
from pullbox.models.config import SystemConfig
from pullbox.models.series import Series
from pullbox.services.scheduled_activity import project_sweep

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from pullbox.core.scheduler_stats import TaskStatus

TASK_IDS = ("sync_new_issues", "refresh_metadata")


@dataclass
class SweepException:
    series_id: int
    reason: str
    issue_id: int | None = None


@dataclass
class MetadataSweep:
    cursor: int = 0
    upper_bound: int = 0
    retry_at: float = 0.0
    active: bool = False
    started_at: float = 0
    ended_at: float = 0
    batches: int = 0
    total: int = 0
    checked: int = 0
    skipped: int = 0
    added: int = 0
    failed: int = 0
    reviews: int = 0
    exceptions: list[SweepException] = field(default_factory=list)
    omitted: int = 0
    wait_reason: str = ""
    held: bool = False

    def record(self, entries: list[SweepException], *, failed: bool = False) -> None:
        self.failed += int(failed)
        self.reviews += int(not failed and bool(entries))
        room = max(0, 100 - len(self.exceptions))
        self.exceptions.extend(entries[:room])
        self.omitted += max(0, len(entries) - room)

    def result(self) -> TaskExecutionResult:
        elapsed = max(0.0, (self.ended_at or datetime.now(UTC).timestamp()) - self.started_at)
        parts = [
            f"{self.checked} of {max(self.checked, self.total)} series checked",
            f"{self.added} new issues",
        ]
        for count, label in (
            (self.skipped, "skipped"),
            (self.reviews, "need review"),
            (self.failed, "failed"),
        ):
            if count:
                parts.append(f"{count} {label}")
        status: TaskStatus
        if self.held:
            return TaskExecutionResult(
                "review", "Held after database restore. Review before starting new work."
            )
        if self.active:
            status = "waiting"
        elif self.failed and self.failed >= self.checked - self.skipped:
            status = "failed"
        elif self.failed or (self.reviews and self.reviews < self.checked - self.skipped):
            status = "partial"
        elif self.reviews:
            status = "review"
        else:
            status = "completed"
        return TaskExecutionResult(
            status,
            ", ".join(parts) + ".",
            elapsed if self.started_at else None,
            datetime.fromtimestamp(self.ended_at, UTC)
            if self.ended_at and not self.active
            else None,
        )


_SWEEP = TypeAdapter(MetadataSweep)


async def load_sweep(session: AsyncSession, task_id: str) -> MetadataSweep:
    row = await session.get(SystemConfig, f"metadata_sweep_{task_id}")
    try:
        state = _SWEEP.validate_json(row.value, strict=True) if row else MetadataSweep()
        if (
            type(state.cursor) is int
            and type(state.upper_bound) is int
            and type(state.active) is bool
            and isinstance(state.retry_at, int | float)
            and math.isfinite(state.retry_at)
            and state.retry_at >= 0
            and 0 <= state.cursor <= state.upper_bound
        ):
            return state
    except (TypeError, ValueError):
        pass
    return MetadataSweep()


async def start_sweep(
    session: AsyncSession, task_id: str, *, eligible: ColumnElement[bool] | None = None
) -> MetadataSweep:
    state = await load_sweep(session, task_id)
    if not state.active:
        predicate = eligible if eligible is not None else Series.comicvine_id.isnot(None)
        upper, total = (
            await session.execute(
                select(func.max(Series.id), func.count(Series.id)).where(predicate)
            )
        ).one()
        state = MetadataSweep(
            upper_bound=upper or 0,
            total=total,
            active=True,
            started_at=datetime.now(UTC).timestamp(),
        )
        await save_sweep(session, task_id, state)
    elif not state.started_at:
        state.started_at = datetime.now(UTC).timestamp()
    await session.commit()
    return state


async def save_sweep(session: AsyncSession, task_id: str, state: MetadataSweep) -> None:
    key = f"metadata_sweep_{task_id}"
    row = await session.get(SystemConfig, key)
    value = json.dumps(asdict(state))
    if row is None:
        session.add(SystemConfig(key=key, value=value, value_type="string"))
    else:
        row.value = value
    if state.started_at:
        resume = None
        if state.active and (state.wait_reason or state.retry_at):
            resume = (
                datetime.fromtimestamp(state.retry_at, UTC)
                if state.retry_at
                else datetime.now(UTC) + timedelta(seconds=60)
            )
        await project_sweep(
            session,
            task_id,
            started=datetime.fromtimestamp(state.started_at, UTC),
            current=state.checked,
            total=max(state.total, state.checked),
            result=state.result(),
            wait=state.wait_reason if state.active else "",
            resume=resume,
            held=state.held,
        )


def schedule_sweep(task_id: str, state: MetadataSweep) -> None:
    if state.active:
        get_scheduler().schedule_task_continuation(
            task_id,
            run_at=max(
                datetime.now(UTC) + timedelta(seconds=60),
                datetime.fromtimestamp(state.retry_at, UTC),
            ),
            interval_seconds=60,
        )
    else:
        get_scheduler().clear_task_continuation(task_id)


async def recover_metadata_sweep_schedules() -> None:
    """Restore interrupted batches without waiting for tomorrow's cron."""
    from pullbox.config import get_settings
    from pullbox.database import get_session_factory
    from pullbox.services.metadata_series_retry import retry_deadline, retry_runtime

    async with get_session_factory()() as session:
        runtime = await retry_runtime(
            session, gcd_api_enabled=get_settings().metadata_gcd_api_v2_enabled
        )
        for task_id in TASK_IDS:
            state = await load_sweep(session, task_id)
            if not state.active and not state.held:
                deadline = await retry_deadline(session, task_id, runtime)
                if deadline is not None:
                    state = MetadataSweep(
                        active=True,
                        retry_at=deadline.timestamp(),
                        started_at=datetime.now(UTC).timestamp(),
                    )
            if state.active:
                state.started_at = state.started_at or datetime.now(UTC).timestamp()
                state.wait_reason = state.wait_reason or "Resuming after restart"
                await save_sweep(session, task_id, state)
                await session.commit()
                schedule_sweep(task_id, state)
