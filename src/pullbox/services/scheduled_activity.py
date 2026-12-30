"""Read-only utility views of scheduler-owned sweeps, not executable utility jobs."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.core.scheduler_history import save_run
from pullbox.core.scheduler_stats import TaskStats
from pullbox.models.operation_progress import (
    OperationProgress,
    OperationProgressType,
)
from pullbox.models.operation_progress import (
    OperationProgressState as State,
)
from pullbox.models.operation_progress import (
    OperationProgressTone as Tone,
)
from pullbox.models.operation_progress import (
    OperationProgressVisibility as Visibility,
)
from pullbox.services.operation_progress import (
    OperationProgressMeasure,
    OperationProgressUpdate,
    publish_operation_progress,
)

if TYPE_CHECKING:
    from datetime import datetime

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.scheduler_stats import TaskExecutionResult

SWEEPS = {
    "sync_new_issues": "Sync New Issues",
    "refresh_metadata": "Refresh Metadata",
    "search_wanted": "Search Wanted",
}


def task_url(task_id: str) -> str:
    return f"/system?tab=tasks#task-{task_id}"


async def project_sweep(
    session: AsyncSession,
    task_id: str,
    *,
    started: datetime,
    current: int,
    total: int,
    result: TaskExecutionResult,
    wait: str = "",
    resume: datetime | None = None,
    held: bool = False,
) -> None:
    """Commit the projection and final history with the cursor, including on crash."""
    done = held or result.status != "waiting"
    attention = held or result.status in {"review", "partial", "failed"}
    if done:
        state = State.FAILED if result.status == "failed" or held else State.COMPLETED
    else:
        state = State.RETRYING if wait or resume else State.RUNNING
    message = (
        "Held after database restore. Review the task before starting new work."
        if held
        else " ".join(filter(None, (wait, result.summary)))
    )
    update = OperationProgressUpdate(
        operation_type=OperationProgressType.UTILITY,
        operation_key=f"scheduled:{task_id}",
        group_key="scheduled_sweep",
        revision=None,
        title=SWEEPS[task_id],
        phase="scheduled",
        state=state,
        started_at=started,
        source_label="System tasks",
        detail_url=task_url(task_id),
        overall=OperationProgressMeasure(
            current=current, total=total, unit="issues" if task_id == "search_wanted" else "series"
        ),
        message=message,
        attention_required=attention,
        visibility=Visibility.PROMINENT
        if state is State.RUNNING
        else Visibility.PASSIVE
        if not done or attention
        else Visibility.QUIET,
        tone=Tone.DANGER if state is State.FAILED else Tone.WARNING if attention else Tone.INFO,
        detail_snapshot={
            "job_type": "scheduled_task",
            "task_id": task_id,
            "controls": [],
            "outcome": "review" if held else result.status if done else state.value,
            "resume_at": resume.isoformat() if not done and resume else None,
        },
    )
    await publish_operation_progress(session, update)
    if done and not held and result.completed_at:
        await save_run(
            session,
            task_id,
            TaskStats(
                last_execution=result.completed_at.isoformat(),
                last_duration_seconds=result.duration_seconds,
                last_status=result.status,
                summary=result.summary,
            ),
        )


async def active_sweeps(session: AsyncSession) -> list[OperationProgress]:
    return list(
        await session.scalars(
            select(OperationProgress)
            .where(
                OperationProgress.operation_type == OperationProgressType.UTILITY,
                OperationProgress.group_key == "scheduled_sweep",
                OperationProgress.state.in_((State.RUNNING, State.RETRYING)),
            )
            .order_by(OperationProgress.started_at, OperationProgress.id)
        )
    )
