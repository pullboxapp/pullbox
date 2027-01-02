"""Review native DC queue identities without exposing client, hash or target details."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.composition import airdcpp
from pullbox.core.exceptions import PullboxError
from pullbox.models.airdcpp import AirDcppAcquisition, AirDcppClientSettings
from pullbox.models.client import DownloadClientConfig
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.issue import IssueStatus
from pullbox.providers.airdcpp.errors import AirDcppEntityNotFoundError
from pullbox.providers.airdcpp.supervisor import AirDcppSupervisorApi, AirDcppSupervisorState
from pullbox.schemas.api_transfers import TransferAction, TransferEffect
from pullbox.services.airdcpp_acquisition import _safe_target_name, lock_queue_intents
from pullbox.services.download_operation_progress import project_download_operation_progress
from pullbox.services.submission_guard import AIRDC_RETRY_PENDING, download_identity


def _blocked() -> PullboxError:
    return PullboxError(
        "Review the AirDC++ queue and file identity in Downloads. No removal was requested.",
        "TRANSFER_INELIGIBLE",
        409,
    )


@dataclass(frozen=True)
class AirTransfer:
    acquisition: AirDcppAcquisition
    priority: int | None
    effect: TransferEffect
    evidence: tuple[object, ...]


async def review_air(
    db: AsyncSession,
    row: DownloadHistory,
    config: DownloadClientConfig,
    action: TransferAction,
    *,
    lock: bool,
) -> AirTransfer:
    stmt = (
        select(AirDcppAcquisition)
        .where(AirDcppAcquisition.download_history_id == row.id)
        .execution_options(populate_existing=True)
    )
    dc = await db.scalar(stmt.with_for_update() if lock else stmt)
    if (
        not dc
        or dc.client_config_id != config.id
        or dc.client_identity != f"airdcpp:{config.id}"
        or not dc.request_key
        or row.download_url != f"airdcpp://intent/{dc.request_key}"
        or row.indexer_id is not None
        or not re.fullmatch("[A-Z2-7]{39}", dc.tth)
        or row.title != dc.original_name
        or row.file_size != dc.size_bytes
        or dc.route_snapshot.get("result_kind") != "file"
        or dc.route_snapshot.get("existing_bundle_owner_acquisition_id") is not None
    ):
        raise _blocked()
    try:
        target = _safe_target_name(dc.original_name)
    except ValueError as exc:
        raise _blocked() from exc
    queue = dc.route_snapshot.get("queue", {})
    if (
        target != dc.original_name
        or not isinstance(queue, dict)
        or queue.get("downloaded_bytes", 0) != 0
        or queue.get("size_bytes", dc.size_bytes) != dc.size_bytes
        or await db.scalar(
            select(AirDcppAcquisition.id)
            .where(
                AirDcppAcquisition.id != dc.id,
                AirDcppAcquisition.client_config_id == config.id,
                or_(
                    AirDcppAcquisition.tth == dc.tth,
                    AirDcppAcquisition.original_name == dc.original_name,
                ),
            )
            .limit(1)
        )
    ):
        raise _blocked()
    settings = await db.scalar(
        select(AirDcppClientSettings)
        .where(AirDcppClientSettings.client_config_id == config.id)
        .execution_options(populate_existing=True)
    )
    if not settings:
        raise _blocked()
    effect: TransferEffect
    if action == "retry":
        if (
            not dc.bundle_id
            or dc.bundle_id < 1
            or row.external_id != f"{dc.client_identity}:bundle:{dc.bundle_id}"
            or dc.client_state != "missing"
            or dc.reconciliation_error != "external_bundle_missing"
            or dc.next_retry_at is not None
            or not row.completed_at
        ):
            raise _blocked()
        effect = "recreate_missing_bundle"
    else:
        if (
            dc.client_state != "reconcile_pending"
            or dc.bundle_id is not None
            or row.external_id is not None
            or dc.reconciliation_error
            not in {"rate_limited", "permission", "authentication", "not_found"}
            or row.state != DownloadState.RETRY_PENDING
            or not row.next_retry_at
            or row.next_retry_at != dc.next_retry_at
            or row.next_retry_at <= datetime.now(UTC)
        ):
            raise _blocked()
        effect = "stop_scheduled_retry"
    evidence = (
        dc.id,
        dc.request_key,
        dc.tth,
        dc.size_bytes,
        dc.original_name,
        dc.client_state,
        dc.bundle_id,
        dc.reconciliation_error,
        dc.remote_target,
        dc.route_snapshot,
        dc.retry_count,
        dc.updated_at,
        settings.id,
        settings.updated_at,
        settings.queue_priority,
        config.username,
    )
    return AirTransfer(dc, settings.queue_priority, effect, evidence)


def original_api(config: DownloadClientConfig) -> AirDcppSupervisorApi:
    registry = airdcpp.get_airdcpp_supervisor_registry()
    supervisor = registry.get(config.id) if registry is not None else None
    if (
        not supervisor
        or supervisor.state is not AirDcppSupervisorState.READY
        or not supervisor.config.enabled
        or supervisor.config.config_id != config.id
        or supervisor.config.client_identity != f"airdcpp:{config.id}"
        or supervisor.config.base_url != config.url
        or supervisor.config.username != config.username
    ):
        raise PullboxError(
            "Check the original AirDC++ client in Settings.", "TRANSFER_UNAVAILABLE", 503
        )
    return supervisor.api_client


async def verify_absent(api: AirDcppSupervisorApi, transfer: AirTransfer) -> None:
    dc = transfer.acquisition
    try:
        if dc.bundle_id is not None:
            try:
                await api.get_queue_bundle(dc.bundle_id)
            except AirDcppEntityNotFoundError:
                pass
            else:
                raise _blocked()
        files = await api.get_queue_files_by_tth(dc.tth)
    except PullboxError:
        raise
    except Exception as exc:
        raise PullboxError(
            "AirDC++ could not verify this transfer.", "TRANSFER_UNAVAILABLE", 503
        ) from exc
    if files != []:
        raise _blocked()


async def recreate_missing(
    db: AsyncSession, row: DownloadHistory, transfer: AirTransfer, api: AirDcppSupervisorApi
) -> bool:
    """Persist a lookup-only recovery claim *before* the one external mutation."""
    dc = transfer.acquisition
    deadline = datetime.now(UTC) + timedelta(minutes=5)
    dc.route_snapshot = dict(dc.route_snapshot, previous_missing_bundle=dc.bundle_id)
    dc.bundle_id = None
    dc.client_state = "recovery_check_pending"
    dc.next_retry_at = deadline
    dc.reconciliation_error = None
    dc.retry_count = dc.max_retries = 0
    row.external_id = None
    row.state = DownloadState.QUEUED
    row.retry_count = row.max_retries = 0
    row.completed_at = None
    row.error_message = AIRDC_RETRY_PENDING
    row.issue.status = IssueStatus.DOWNLOADING
    await project_download_operation_progress(db, row)
    identity = download_identity(row)
    client_id, tth, name, size = dc.client_config_id, dc.tth, dc.original_name, dc.size_bytes
    await db.commit()
    try:
        added = await api.create_file_bundle(
            tth=tth, size=size, target_name=name, priority=transfer.priority
        )
    except Exception:
        # Lost acknowledgement: the normal reconciler may reconnect, never resend.
        return False
    if added.merged is not False or added.id <= 0:
        return False
    try:
        await lock_queue_intents(db, client_id)
        # The review eagerly loads Issue and Series using nullable outer joins.
        await db.refresh(row, with_for_update={"of": DownloadHistory})
        await db.refresh(dc, with_for_update=True)
        if (
            dc.client_state != "recovery_check_pending"
            or dc.next_retry_at != deadline
            or dc.bundle_id is not None
            or dc.download_history_id != row.id
            or (dc.client_config_id, dc.tth, dc.original_name, dc.size_bytes)
            != (client_id, tth, name, size)
            or row.state != DownloadState.QUEUED
            or row.external_id is not None
            or download_identity(row) != identity
            or row.imported_at
            or row.final_path
            or row.submission_hold is not None
            or await db.scalar(
                select(AirDcppAcquisition.id)
                .where(
                    AirDcppAcquisition.client_config_id == client_id,
                    AirDcppAcquisition.bundle_id == added.id,
                )
                .limit(1)
            )
        ):
            return False
        dc.bundle_id = added.id
        dc.remote_target = None
        dc.last_reconciled_at = None
        dc.client_state = "source_search_pending"
        dc.next_retry_at = datetime.now(UTC)
        snapshot = dict(dc.route_snapshot)
        snapshot.pop("queue", None)
        dc.route_snapshot = snapshot
        row.external_id = f"{dc.client_identity}:bundle:{added.id}"
        row.state = DownloadState.SENT
        row.error_message = None
        await db.flush()
        await project_download_operation_progress(db, row)
    except (IntegrityError, ValueError):
        await db.rollback()
        return False
    return True
