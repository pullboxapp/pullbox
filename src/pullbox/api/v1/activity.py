"""Authenticated API for persistent global background activity."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from pullbox.api.deps import (  # noqa: TC001 - FastAPI resolves route annotations
    AuthenticatedStreamUser,
    AuthenticatedUser,
    DbSession,
)
from pullbox.models.download import DownloadHistory
from pullbox.models.operation_progress import OperationProgressState, OperationProgressType
from pullbox.schemas.operation_progress import (
    OperationAcknowledgementRead,
    OperationActivityRead,
    OperationItemProgressRead,
    OperationProgressMeasureRead,
    OperationProgressRead,
)
from pullbox.services.download_history_classification import download_history_clause
from pullbox.services.download_operation_progress import download_recovery_url
from pullbox.services.operation_activity import acknowledge_operation, list_operation_activity
from pullbox.services.post_processing_operation_progress import post_processing_history_url
from pullbox.utilities.sse import subscribe

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from pullbox.models.operation_progress import OperationProgress

router = APIRouter(prefix="/activity", tags=["activity"])
_HEARTBEAT_SECONDS = 15.0


def operation_progress_read(operation: OperationProgress) -> OperationProgressRead:
    """Serialize one ORM projection without exposing internal model structure."""
    detail_url = operation.detail_url
    key = operation.operation_key
    if key.isascii() and key.isdecimal() and len(key) <= 19 and 0 < int(key) < 2**63:
        if (
            operation.operation_type is OperationProgressType.POST_PROCESSING
            and operation.state is OperationProgressState.FAILED
        ):
            detail_url = post_processing_history_url(int(key))
        elif (
            operation.operation_type is OperationProgressType.DOWNLOAD
            and detail_url == "/downloads"
            and operation.detail_snapshot.get("recovery_label")
        ):
            detail_url = download_recovery_url(int(key))
    item = None
    if operation.item_key is not None and operation.item_label is not None:
        item = OperationItemProgressRead(
            key=operation.item_key,
            label=operation.item_label,
            phase=operation.item_phase or operation.phase,
            message=operation.item_message or "",
            current=operation.item_current,
            total=operation.item_total,
            percent=operation.item_percent,
            unit=operation.item_unit,
            indeterminate=operation.item_indeterminate,
        )
    return OperationProgressRead(
        id=operation.id,
        operation_type=operation.operation_type,
        operation_key=operation.operation_key,
        group_key=operation.group_key,
        state=operation.state,
        phase=operation.phase,
        title=operation.title,
        message=operation.message,
        source_label=operation.source_label,
        detail_url=detail_url,
        visibility=operation.visibility,
        tone=operation.tone,
        attention_required=operation.attention_required,
        acknowledged_at=operation.acknowledged_at,
        revision=operation.revision,
        overall=OperationProgressMeasureRead(
            current=operation.overall_current,
            total=operation.overall_total,
            percent=operation.overall_percent,
            unit=operation.overall_unit,
            indeterminate=operation.overall_indeterminate,
        ),
        item=item,
        rate=operation.rate,
        rate_unit=operation.rate_unit,
        eta_seconds=operation.eta_seconds,
        detail_snapshot=operation.detail_snapshot,
        started_at=operation.started_at,
        completed_at=operation.completed_at,
        last_event_at=operation.last_event_at,
        updated_at=operation.updated_at,
    )


@router.get("", response_model=OperationActivityRead)
async def get_activity(
    request: Request,
    _user: AuthenticatedUser,
    session: DbSession,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> OperationActivityRead:
    """Return visible active, recent, and attention-requiring operations."""
    activity = await list_operation_activity(session, limit=limit, offset=offset)
    operations = [operation_progress_read(item) for item in activity.operations]
    # Some older transfer failures were published as post-processing operations.
    # Resolve their current owner in one query, without rewriting activity on a GET.
    failures = {
        int(item.operation_key): item
        for item in operations
        if item.operation_type == OperationProgressType.POST_PROCESSING
        and item.state == OperationProgressState.FAILED
        and item.operation_key.isascii()
        and item.operation_key.isdecimal()
        and len(item.operation_key) <= 19
        and 0 < int(item.operation_key) < 2**63
    }
    if failures:
        transfer_ids = await session.scalars(
            select(DownloadHistory.id).where(
                DownloadHistory.id.in_(failures), download_history_clause()
            )
        )
        for did in transfer_ids:
            failures[did].detail_url = f"/downloads?tab=history&history_id={did}#history-item-{did}"
    # Short request-spacing waits are live, not durable job state. Read them
    # without changing the checkpoint revision underneath an in-flight lookup.
    queue = getattr(request.app.state, "series_sync", None)
    if queue is not None:
        for item in operations:
            if (
                item.operation_type is OperationProgressType.UTILITY
                and item.state is OperationProgressState.RUNNING
                and item.detail_snapshot.get("job_type") == "series_metadata_sync"
                and (until := queue.spacing_until(item.operation_key)) is not None
            ):
                item.message = "Waiting for LOCG request spacing"
                item.detail_snapshot["resume_at"] = until.isoformat()
    return OperationActivityRead(
        operations=operations,
        active_count=activity.active_count,
        spinner_count=activity.spinner_count,
        attention_count=activity.attention_count,
        total_count=activity.total_count,
        refresh_after_ms=activity.refresh_after_ms,
    )


@router.post("/{operation_id}/acknowledge", response_model=OperationAcknowledgementRead)
async def acknowledge_activity(
    operation_id: int,
    _user: AuthenticatedUser,
    session: DbSession,
) -> OperationAcknowledgementRead:
    """Acknowledge one attention item so it can leave the global popover."""
    operation = await acknowledge_operation(session, operation_id)
    if operation is None:
        raise HTTPException(status_code=404, detail="Activity item not found")
    return OperationAcknowledgementRead(acknowledged=True)


async def _iter_activity_events() -> AsyncIterator[str]:
    yield "event: ready\ndata: {}\n\n"
    async with subscribe("activity") as queue:
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=_HEARTBEAT_SECONDS)
            except TimeoutError:
                yield ": heartbeat\n\n"
                continue
            if event is None:
                break
            yield event.format_sse()


@router.get("/stream", response_class=StreamingResponse)
async def stream_activity(_user: AuthenticatedStreamUser) -> StreamingResponse:
    """Stream lightweight invalidations; clients hydrate from the durable API."""
    return StreamingResponse(
        _iter_activity_events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
