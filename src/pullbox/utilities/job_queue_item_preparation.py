"""Prepare utility job items for dispatch."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING, Any

from sqlalchemy import insert, select, tuple_

from pullbox.services.utility_operation_progress import project_utility_operation_progress
from pullbox.utilities.job_queue_items import generated_rows
from pullbox.utilities.job_queue_state import transition_job_state
from pullbox.utilities.models import ItemState, JobState, UtilityJob, UtilityJobItem

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from pullbox.utilities.base_executor import JobExecutor

WINDOW_SIZE = 128


@dataclass(frozen=True, slots=True)
class PreparedDispatchItems:
    """Only the first window is materialized while the worker pool is prepared."""

    job_context: dict[str, Any] | None
    pending_items: list[UtilityJobItem]

    async def windows(
        self, session_factory: Any, job_id: str
    ) -> AsyncIterator[list[UtilityJobItem]]:
        window = self.pending_items
        while window:
            yield window
            if len(window) < WINDOW_SIZE:
                return
            last = window[-1]
            window = await _pending(session_factory, job_id, (last.item_index, last.id))


async def _pending(
    session_factory: Any, job_id: str, after: tuple[int, str] | None = None
) -> list[UtilityJobItem]:
    # OFFSET would skip rows as checkpoints remove completed items from this set.
    item = UtilityJobItem
    query = select(item).where(item.job_id == job_id, item.state == ItemState.PENDING)
    if after is not None:
        query = query.where(tuple_(item.item_index, item.id) > after)
    async with session_factory() as session:
        result = await session.scalars(query.order_by(item.item_index, item.id).limit(WINDOW_SIZE))
        return list(result)


async def mark_item_generation_failed(
    session: Any,
    *,
    job_id: str,
    exc: BaseException,
) -> bool:
    """Mark a dispatch job failed because item generation could not complete."""
    job = await session.get(UtilityJob, job_id)
    if job is None:
        return False

    transition_job_state(job, JobState.FAILED)
    from pullbox.core.log_sanitizer import sanitize_log_string

    job.error_message = sanitize_log_string(f"Item generation failed: {exc}")
    await project_utility_operation_progress(session, job)
    await session.commit()
    return True


async def prepare_dispatch_items(
    session_factory: Any,
    *,
    job_id: str,
    executor: JobExecutor,
    config: dict[str, Any],
) -> PreparedDispatchItems | None:
    """Build context, create generated items once, then load pending items."""
    async with session_factory() as session:
        job_context = await executor.build_job_context(session, config)
        exists = await session.scalar(
            select(UtilityJobItem.id).where(UtilityJobItem.job_id == job_id).limit(1)
        )
        if exists is None:
            current_job = await session.get(UtilityJob, job_id)
            if current_job is None:
                return None
            items_data = await executor.run_generate_items(config, job_context)
            # A partial plan must never be mistaken for a complete plan on restart.
            total = 0
            for rows in batched(generated_rows(job_id, items_data), WINDOW_SIZE):
                await session.execute(insert(UtilityJobItem), list(rows))
                total += len(rows)
            current_job.total_items = total
            await session.commit()

    return PreparedDispatchItems(
        job_context=job_context,
        pending_items=await _pending(session_factory, job_id),
    )
