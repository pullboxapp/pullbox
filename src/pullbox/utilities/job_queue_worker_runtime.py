"""Worker runtime setup helpers for utility queue dispatch."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from inspect import Parameter, signature
from typing import TYPE_CHECKING, Any

from pullbox.utilities.base_executor import ExecutionMode, ItemResult, ProcessedItem
from pullbox.utilities.models import JobType
from pullbox.utilities.saved_previews import AnalysisExecutor

if TYPE_CHECKING:
    from collections.abc import Callable

    from pullbox.utilities.base_executor import JobExecutor


@dataclass(frozen=True, slots=True)
class WorkerRuntime:
    """Execution mode, batch sizing, and worker pool for a dispatch run."""

    execution_mode: ExecutionMode
    batch_size: int
    worker_pool: Any


def build_worker_runtime(
    *,
    executor: JobExecutor,
    config: dict[str, Any],
    job_context: dict[str, Any] | None,
    worker_count: int,
    worker_pool_factory: Callable[..., Any],
) -> WorkerRuntime:
    """Build the worker pool and batch size for one utility dispatch run."""
    execution_mode = executor.get_execution_mode(config, job_context)
    batch_size = worker_count
    if execution_mode == ExecutionMode.SERIAL:
        batch_size = 1
    elif isinstance(executor, AnalysisExecutor):
        # One database read, not one concurrent worker per result.
        batch_size = executor.batch_size
    elif execution_mode == ExecutionMode.ASYNC:
        batch_size = min(2, worker_count) if executor.independent_reads(config) else 1
    factory_signature = signature(worker_pool_factory)
    accepts_execution_mode = "execution_mode" in factory_signature.parameters or any(
        param.kind == Parameter.VAR_KEYWORD for param in factory_signature.parameters.values()
    )
    if accepts_execution_mode:
        worker_pool = worker_pool_factory(
            execution_mode=execution_mode,
            max_workers=worker_count,
        )
    else:
        worker_pool = worker_pool_factory(max_workers=worker_count)
    return WorkerRuntime(
        execution_mode=execution_mode,
        batch_size=batch_size,
        worker_pool=worker_pool,
    )


async def _iter_rollback_processed_items(
    *,
    payloads: list[dict[str, Any]],
    executor: JobExecutor,
    config: dict[str, Any],
    job_context: dict[str, Any] | None,
) -> Any:
    """Run rollback work inline to preserve rollback executor DB boundaries."""
    runner = getattr(executor, "run_process_item", None)
    for payload in payloads:
        if runner is not None:
            processed = runner(payload, config, job_context)
        else:
            processed = executor.process_item(payload, config)
        processed.worker_id = 1
        yield processed


async def _iter_async_processed_items(
    *,
    payloads: list[dict[str, Any]],
    executor: JobExecutor,
    config: dict[str, Any],
    job_context: dict[str, Any] | None,
) -> Any:
    if isinstance(executor, AnalysisExecutor):
        for result in await executor.analyze_batch(payloads, job_context):
            yield result
        return
    if len(payloads) > 1 and executor.independent_reads(config):
        # Drain the readers before committing, so no read session holds up a writer.
        # Keep result order stable for receipts, signatures and deterministic resume.
        async with asyncio.TaskGroup() as group:
            reads = [
                group.create_task(_preview_read(executor, payload, config, job_context))
                for payload in payloads
            ]
        for index, task in enumerate(reads, 1):
            processed = task.result()
            processed.worker_id = index
            yield processed
        return
    for payload in payloads:
        processed = await executor.process_item_async(payload, config, job_context)
        processed.worker_id = 1
        yield processed


async def _preview_read(
    executor: JobExecutor,
    payload: dict[str, Any],
    config: dict[str, Any],
    context: dict[str, Any] | None,
) -> ProcessedItem:
    try:
        return await executor.process_item_async(payload, config, context)
    except Exception as exc:
        return ProcessedItem(
            payload["id"],
            ItemResult.FAILED,
            error_message=f"Preview failed ({type(exc).__name__}). Check the record and retry.",
        )


def build_processed_item_stream(
    *,
    job_type: str,
    worker_pool: Any,
    payloads: list[dict[str, Any]],
    executor: JobExecutor,
    config: dict[str, Any],
    job_context: dict[str, Any] | None,
) -> Any:
    """Return the async processed-item stream for one batch."""
    if executor.get_execution_mode(config, job_context) is ExecutionMode.ASYNC:
        return _iter_async_processed_items(
            payloads=payloads, executor=executor, config=config, job_context=job_context
        )
    if job_type == JobType.ROLLBACK:
        return _iter_rollback_processed_items(
            payloads=payloads,
            executor=executor,
            config=config,
            job_context=job_context,
        )

    try:
        return worker_pool.iter_batch_results(
            payloads,
            executor,
            config,
            job_context,
        )
    except TypeError:
        return worker_pool.iter_batch_results(
            payloads,
            executor,
            config,
        )
