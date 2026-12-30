"""Adapter from post-processing lifecycle state to shared operation progress."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from pullbox.core.partial_issue import (
    INCOMPLETE_RECOVERY_DISMISSED,
    QUIET_METADATA_RECOVERY_MESSAGES,
)
from pullbox.models.download import DownloadClientType, DownloadState
from pullbox.models.operation_progress import (
    OperationProgressState,
    OperationProgressTone,
    OperationProgressType,
    OperationProgressVisibility,
)
from pullbox.services.direct_artifact_pack import PACK_FULFILLED_MESSAGE
from pullbox.services.operation_progress import (
    OperationProgressMeasure,
    OperationProgressUpdate,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.download import DownloadHistory


def _snapshot_value(snapshot: Any | None, name: str) -> object | None:
    return getattr(snapshot, name, None) if snapshot is not None else None


def _phase_value(snapshot: Any | None) -> str:
    phase = _snapshot_value(snapshot, "phase")
    value = getattr(phase, "value", phase)
    return str(value or "post_processing")


def _phase_label(snapshot: Any | None) -> str:
    label = _snapshot_value(snapshot, "phase_label")
    if isinstance(label, str) and label:
        return label
    return _phase_value(snapshot).replace("_", " ").capitalize()


def _download_client_value(client: object) -> str:
    if isinstance(client, DownloadClientType):
        return client.value
    value = getattr(client, "value", client)
    if isinstance(value, str) and value:
        return value
    return "unknown"


def _source_label(client: object) -> str:
    client_value = _download_client_value(client)
    try:
        client_type = DownloadClientType(client_value)
    except ValueError:
        return client_value.replace("_", " ").title()
    labels = {
        DownloadClientType.AIRDCPP: "AirDC++",
        DownloadClientType.DIRECT: "Direct download",
        DownloadClientType.QBITTORRENT: "qBittorrent",
        DownloadClientType.SABNZBD: "SABnzbd",
        DownloadClientType.NZBGET: "NZBGet",
    }
    return labels.get(client_type, client_type.value.replace("_", " ").title())


def post_processing_history_url(download_id: int) -> str:
    return f"/post-processing?tab=history&history_id={download_id}#pp-history-item-{download_id}"


def build_post_processing_operation_update(
    download: DownloadHistory,
    snapshot: Any | None = None,
) -> OperationProgressUpdate:
    """Build truthful post-processing progress without invented phase percentages."""
    download_client_value = _download_client_value(download.download_client)
    phase = _phase_value(snapshot)
    is_failed = DownloadState(download.state) is DownloadState.FAILED
    superseded = (
        is_failed
        and download_client_value == "direct"
        and getattr(download, "error_message", None)
        in {PACK_FULFILLED_MESSAGE, *QUIET_METADATA_RECOVERY_MESSAGES}
    )
    is_complete = phase == "import_complete" or getattr(download, "imported_at", None) is not None
    if is_failed:
        state = OperationProgressState.FAILED
        tone = OperationProgressTone.DANGER
    elif is_complete:
        state = OperationProgressState.COMPLETED
        tone = OperationProgressTone.SUCCESS
    else:
        state = OperationProgressState.RUNNING
        tone = OperationProgressTone.INFO

    total = _snapshot_value(snapshot, "transfer_total_bytes")
    current = _snapshot_value(snapshot, "transfer_done_bytes")
    total_bytes = int(total) if isinstance(total, int | float) and total > 0 else None
    current_bytes = int(current) if isinstance(current, int | float) and current >= 0 else None
    if is_complete:
        file_size = getattr(download, "file_size", None)
        if total_bytes is None and isinstance(file_size, int | float) and file_size > 0:
            total_bytes = int(file_size)
        current_bytes = total_bytes or current_bytes

    rate = _snapshot_value(snapshot, "transfer_speed_bytes")
    eta = _snapshot_value(snapshot, "transfer_eta_seconds")
    message = getattr(download, "error_message", None) if is_failed else _phase_label(snapshot)
    from pullbox.services.post_processing_recovery import last_processing_reason

    dismissed = is_failed and last_processing_reason(download) == "dismissed"
    if dismissed:
        message = "Recovery dismissed. Files were left unchanged."
        superseded = True
    if is_failed and not superseded:
        reason = last_processing_reason(download)
        if reason in {"file_metadata", "file_conversion"}:
            phase = reason
            tone = OperationProgressTone.WARNING
            message = (
                "Library copy saved. Check conversion settings in Post-processing."
                if reason == "file_conversion"
                else "Library copy saved. Review metadata in Post-processing."
            )
        else:
            phase = "failed"
    return OperationProgressUpdate(
        operation_type=OperationProgressType.POST_PROCESSING,
        operation_key=str(download.id),
        group_key="downloads",
        revision=None,
        state=state,
        phase=(
            "dismissed"
            if dismissed or (superseded and download.error_message == INCOMPLETE_RECOVERY_DISMISSED)
            else "superseded"
            if superseded
            else phase
        ),
        title=download.title,
        message=message or "Post-processing",
        source_label=_source_label(download.download_client),
        detail_url=post_processing_history_url(download.id) if is_failed else "/post-processing",
        visibility=OperationProgressVisibility.QUIET
        if superseded
        else OperationProgressVisibility.PROMINENT,
        tone=OperationProgressTone.INFO if superseded else tone,
        attention_required=is_failed and not superseded,
        overall=OperationProgressMeasure(
            current=current_bytes,
            total=total_bytes,
            percent=100.0 if is_complete else None,
            unit="bytes" if total_bytes is not None or current_bytes is not None else None,
        ),
        rate=float(rate) if isinstance(rate, int | float) else None,
        rate_unit="bytes_per_second",
        eta_seconds=int(eta) if isinstance(eta, int | float) else None,
        detail_snapshot={
            "download_id": download.id,
            "issue_id": download.issue_id,
            "client": download_client_value,
        },
        started_at=getattr(download, "post_processing_claimed_at", None)
        or getattr(download, "completed_at", None),
        event_at=datetime.now(UTC),
    )


async def project_post_processing_operation_progress(
    session: AsyncSession,
    download: DownloadHistory,
    snapshot: Any | None = None,
) -> None:
    """Persist one post-processing operation through the shared publisher."""
    from pullbox.services.operation_progress import publish_operation_progress

    await publish_operation_progress(
        session,
        build_post_processing_operation_update(download, snapshot),
    )


def queue_post_processing_phase(download: DownloadHistory, phase: Any) -> None:
    """Queue a coalesced phase update from synchronous orchestration callbacks."""
    snapshot = SimpleNamespace(
        phase=phase,
        phase_label=getattr(phase, "label", str(phase)),
        transfer_done_bytes=None,
        transfer_total_bytes=None,
        transfer_speed_bytes=None,
        transfer_eta_seconds=None,
    )
    queue_post_processing_snapshot(download, snapshot)


def queue_post_processing_snapshot(
    download: DownloadHistory,
    snapshot: Any | None,
) -> None:
    """Schedule coalesced persistence without blocking file-processing callbacks."""
    from pullbox.services.operation_progress_dispatch import queue_operation_progress

    task = asyncio.get_running_loop().create_task(
        queue_operation_progress(build_post_processing_operation_update(download, snapshot))
    )
    task.add_done_callback(_consume_queue_error)


def _consume_queue_error(task: asyncio.Task[None]) -> None:
    if task.cancelled():
        return
    task.exception()
