"""Local transfer reviews and guarded commands to the original download client."""

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import monotonic
from typing import Protocol, runtime_checkable

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from pullbox.composition import providers, services
from pullbox.core.exceptions import NotFoundError, ProviderError, PullboxError
from pullbox.core.operation_logging import committed_event
from pullbox.models.client import DownloadClientConfig
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.indexer import IndexerConfig
from pullbox.models.issue import Issue, IssueStatus
from pullbox.providers.base import DownloadClient, DownloadClientError, ProviderRegistry
from pullbox.schemas.api_transfers import TransferAction, TransferEffect, TransferResult
from pullbox.services.api_acquisition import submission_failed
from pullbox.services.api_airdcpp_transfers import (
    AirTransfer,
    original_api,
    recreate_missing,
    review_air,
    verify_absent,
)
from pullbox.services.api_direct_transfers import DirectTransfer, apply_direct, review_direct
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.download_history_classification import DOWNLOAD_QUEUE_STATES
from pullbox.services.download_operation_progress import project_download_operation_progress
from pullbox.services.download_operation_reconciliation import retire_download_operations
from pullbox.services.intervention_policy import InterventionConflictError, check_download_target
from pullbox.services.issue_acquisition import (
    active_direct_download,
    active_issue_download,
    registered_file,
)
from pullbox.services.submission_guard import (
    UNCONFIRMED,
    SubmissionHeldError,
    check_submission_slot,
    download_identity,
    is_submission_hold,
)
from pullbox.tasks.download_progress import clear_download_progress

logger = structlog.get_logger(__name__)
_ACTIVE = (DownloadState.SENT, DownloadState.DOWNLOADING, DownloadState.PAUSED)


@runtime_checkable
class _QueueOnly(Protocol):
    async def cancel_queued(self, external_id: str) -> bool: ...


@dataclass(frozen=True)
class Approval:
    key: ApiPrincipal
    download_id: int
    action: TransferAction
    proof: bytes = field(repr=False)
    created: float = field(default_factory=monotonic)


@dataclass(frozen=True)
class Plan:
    row: DownloadHistory
    config: DownloadClientConfig | None
    effect: TransferEffect
    proof: bytes = field(repr=False)
    native: DirectTransfer | AirTransfer | None = field(default=None, repr=False)


def changed() -> PullboxError:
    return PullboxError(
        "This transfer or its approval changed. Review Downloads again.", "TRANSFER_CHANGED", 409
    )


def _blocked(message: str) -> PullboxError:
    return PullboxError(message, "TRANSFER_INELIGIBLE", 409)


def _unavailable() -> PullboxError:
    return PullboxError(
        "Check the original client and Downloads before taking further action.",
        "TRANSFER_UNAVAILABLE",
        503,
    )


async def _check_common(db: AsyncSession, row: DownloadHistory, action: TransferAction) -> None:
    native = row.download_client in (DownloadClientType.DIRECT, DownloadClientType.AIRDCPP)
    if row.protocol != row.download_client.acquisition_protocol:
        raise _blocked("The transfer protocol could not be verified.")
    if (
        row.submission_hold is not None
        or row.error_message == UNCONFIRMED
        or row.replace_existing_file
        or (row.downloaded_path is not None and (native or action == "retry"))
        or row.final_path is not None
        or (row.completed_at and not (native and action == "retry"))
        or row.imported_at
        or row.post_processing_claim_token is not None
        or row.post_processing_claimed_at
        or row.post_processing_size_approval is not None
    ):
        raise _blocked("Review the hold, replacement or retained file in Downloads.")
    if action == "retry":
        if row.state != DownloadState.FAILED or row.cancelled or row.next_retry_at:
            raise _blocked("Only failed, unscheduled transfers can be retried.")
        try:
            await check_download_target(db, row.issue_id, {row.title}, serialize=False, retry=True)
        except InterventionConflictError as exc:
            raise _blocked(str(exc)) from exc


async def _effect(db: AsyncSession, row: DownloadHistory, action: TransferAction) -> TransferEffect:
    kind = row.download_client
    if not (kind.is_torrent or kind.is_usenet):
        raise _blocked("This client does not support the requested action.")
    if action == "retry":
        if not (
            row.download_url.startswith(("https://", "http://"))
            or (kind.is_torrent and row.download_url.lower().startswith("magnet:?"))
        ):
            raise _blocked("The original download source is unavailable.")
        if (
            kind.is_torrent
            and not row.download_url.lower().startswith("magnet:?")
            and not row.indexer_id
        ):
            raise _blocked("The original indexer is unavailable.")
        return "retry_once"
    if row.state == DownloadState.RETRY_PENDING and row.next_retry_at:
        return "stop_scheduled_retry"
    if row.state not in _ACTIVE or not row.external_id or row.next_retry_at:
        raise _blocked("This download is not an active, identified transfer.")
    if kind == DownloadClientType.NZBGET:
        raise _blocked("NZBGet cannot guarantee queue-only removal with files preserved.")
    pattern = (
        r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})" if kind.is_torrent else r"SABnzbd_nzo_[A-Za-z0-9_-]+"
    )
    if not re.fullmatch(pattern, row.external_id):
        raise _blocked("The transfer ID could not be verified.")
    if await db.scalar(
        select(DownloadHistory.id)
        .where(
            DownloadHistory.id != row.id,
            DownloadHistory.download_client_config_id == row.download_client_config_id,
            DownloadHistory.external_id == row.external_id,
            DownloadHistory.state.in_(DOWNLOAD_QUEUE_STATES),
        )
        .limit(1)
    ):
        raise _blocked("Several downloads refer to this transfer.")
    return "cancel_transfer"


async def prepare(
    db: AsyncSession,
    download_id: int,
    action: TransferAction,
    *,
    expected: bytes | None = None,
    lock: bool = False,
) -> Plan:
    if lock:
        issue_id = await db.scalar(
            select(DownloadHistory.issue_id).where(DownloadHistory.id == download_id)
        )
        if issue_id is None:
            raise changed()
        await check_submission_slot(db, issue_id)
    stmt = (
        select(DownloadHistory)
        .options(joinedload(DownloadHistory.issue).joinedload(Issue.series))
        .where(DownloadHistory.id == download_id)
        .execution_options(populate_existing=True)
    )
    row = await db.scalar(stmt.with_for_update(of=DownloadHistory) if lock else stmt)
    if row is None:
        if expected is not None:
            raise changed()
        raise NotFoundError("Download", download_id)
    await _check_common(db, row, action)
    native: DirectTransfer | AirTransfer | None = None
    config = None
    if row.download_client == DownloadClientType.DIRECT:
        native = await review_direct(db, row, action, lock=lock)
        effect = native.effect
    else:
        if not row.download_client_config_id:
            raise _blocked("This download has no verified original client.")
        config = await db.get(
            DownloadClientConfig,
            row.download_client_config_id,
            populate_existing=True,
            with_for_update=lock,
        )
        if not config or not config.enabled or config.client_type != row.download_client:
            raise _blocked("Check the original client in Settings.")
        if row.download_client == DownloadClientType.AIRDCPP:
            native = await review_air(db, row, config, action, lock=lock)
            effect = native.effect
        else:
            effect = await _effect(db, row, action)
    issue = row.issue
    if action == "cancel" and (
        issue.status == IssueStatus.OWNED
        or await db.scalar(
            select(
                registered_file()
                | active_issue_download(excluding=row.id)
                | active_direct_download(
                    excluding=native.attempt.id if isinstance(native, DirectTransfer) else None
                )
            ).where(Issue.id == row.issue_id)
        )
    ):
        raise _blocked("Check the library copy or competing transfers before cancelling.")
    source = None
    if action == "retry" and row.indexer_id is not None:
        index = await db.get(
            IndexerConfig, row.indexer_id, populate_existing=True, with_for_update=lock
        )
        if (
            not index
            or not index.enabled
            or not index.manager_available
            or (index.disabled_until and index.disabled_until > datetime.now(UTC))
        ):
            raise _blocked("The original indexer is unavailable.")
        source = (index.id, index.url, index.updated_at)
    # Bind private transfer and destination evidence without retaining connection details.
    evidence = (
        effect,
        download_identity(row),
        row.state,
        row.external_id,
        row.downloaded_path,
        row.created_at,
        row.updated_at,
        row.error_message,
        row.sent_at,
        row.next_retry_at,
        row.retry_count,
        row.max_retries,
        issue.status,
        issue.manual_skip,
        issue.updated_at,
        issue.series_id,
        issue.series.updated_at,
        row.completed_at,
        (config.url, config.created_at, config.updated_at, config.category, config.download_dir)
        if config
        else None,
        native.evidence if native else None,
        source,
    )
    proof = hashlib.sha256(json.dumps(evidence, default=str).encode()).digest()
    if expected is not None and proof != expected:
        raise changed()
    return Plan(row, config, effect, proof, native)


async def _cancel_remote(db: AsyncSession, plan: Plan, client: DownloadClient) -> DownloadHistory:
    row = plan.row
    external_id = row.external_id
    if not external_id:
        raise changed()
    await db.commit()
    try:
        matches = [item for item in await client.get_queue() if item.external_id == external_id]
    except Exception as exc:
        raise _unavailable() from exc
    if (
        len(matches) != 1
        or matches[0].state not in ("queued", "downloading", "paused")
        or not 0 <= matches[0].progress < 1
    ):
        raise _blocked("The exact active transfer could not be verified in the client queue.")
    await prepare(db, row.id, "cancel", expected=plan.proof, lock=True)
    # Invalidate competing approvals before client I/O. A lost acknowledgement must
    # not let a subsequent monitor failure schedule another handoff.
    row.updated_at = datetime.now(UTC)
    row.max_retries = 0
    await db.flush()
    claimed = await prepare(db, row.id, "cancel")
    await db.commit()
    try:
        if row.download_client.is_torrent:
            removed = await client.remove_download(external_id, delete_files=False)
        else:
            removed = isinstance(client, _QueueOnly) and await client.cancel_queued(external_id)
    except Exception as exc:
        raise _unavailable() from exc
    if removed is not True:
        raise _unavailable()
    return (await prepare(db, row.id, "cancel", expected=claimed.proof, lock=True)).row


async def _cancel(db: AsyncSession, row: DownloadHistory) -> None:
    row.state = DownloadState.FAILED
    row.error_message = "Cancelled by user"
    row.next_retry_at = None
    row.max_retries = 0
    if row.issue.status == IssueStatus.DOWNLOADING:
        row.issue.status = IssueStatus.SKIPPED if row.issue.manual_skip else IssueStatus.WANTED
    await retire_download_operations(db, row.id)
    await project_download_operation_progress(db, row)


async def _direct(db: AsyncSession, approval: Approval, transfer: DirectTransfer) -> None:
    from pullbox.tasks.direct_acquisition_task import get_direct_acquisition_runner

    try:
        runner = get_direct_acquisition_runner()
    except RuntimeError as exc:
        raise _unavailable() from exc

    async def claim() -> int | None:
        plan = await prepare(
            db, approval.download_id, approval.action, expected=approval.proof, lock=True
        )
        if not isinstance(plan.native, DirectTransfer):
            raise changed()
        await apply_direct(db, plan.native, plan.row)
        if approval.action == "cancel":
            await _cancel(db, plan.row)
        await _commit(db, plan.row, approval.action)
        return plan.native.artifact.id if approval.action == "retry" else None

    await db.commit()
    if not await runner.apply_reviewed(transfer.attempt.id, claim):
        raise changed()


async def _commit(db: AsyncSession, row: DownloadHistory, action: TransferAction) -> None:
    committed_event(
        db,
        logger,
        "download_transfer_review_applied",
        download_id=row.id,
        issue_id=row.issue_id,
        action=action,
        client=row.download_client.value,
        state=row.state.value,
    )
    await db.commit()
    if action == "cancel":
        clear_download_progress(row.id)


async def confirm(db: AsyncSession, approval: Approval) -> TransferResult:
    did = approval.download_id
    action = approval.action
    try:
        plan = await prepare(db, did, action, expected=approval.proof)
        row = plan.row
        if isinstance(plan.native, DirectTransfer):
            await _direct(db, approval, plan.native)
            return TransferResult(
                download_id=did, action=action, state="sent" if action == "retry" else "cancelled"
            )
        if plan.config is None:
            raise changed()
        if isinstance(plan.native, AirTransfer):
            api = original_api(plan.config)
            await db.commit()
            await verify_absent(api, plan.native)
            reviewed = await prepare(db, did, action, expected=approval.proof, lock=True)
            if (
                not isinstance(reviewed.native, AirTransfer)
                or not reviewed.config
                or original_api(reviewed.config) is not api
            ):
                raise changed()
            row = reviewed.row
            if action == "retry":
                if not await recreate_missing(db, row, reviewed.native, api):
                    await db.rollback()
                    return TransferResult(download_id=did, action=action, state="unconfirmed")
            else:
                dc = reviewed.native.acquisition
                dc.client_state = "cancelled"
                dc.reconciliation_error = None
                dc.next_retry_at = None
                row.completed_at = datetime.now(UTC)
        elif plan.effect == "stop_scheduled_retry":
            row = (await prepare(db, did, action, expected=approval.proof, lock=True)).row
        else:
            registry = ProviderRegistry()
            await providers.register_download_clients(db, registry, config_id=plan.config.id)
            if action == "retry" and row.download_client.is_torrent and row.indexer_id is not None:
                await providers.register_indexers(db, registry)
            service = services.build_download_service(registry)
            client = service.get_client_for_config(plan.config.id, row.download_client)
            if not client:
                raise _unavailable()
            if action == "cancel":
                row = await _cancel_remote(db, plan, client)
            else:
                client_config = plan.config

                async def claim() -> None:
                    await prepare(db, did, action, expected=approval.proof, lock=True)

                await db.commit()
                await service.retry_once(db, row, client_config, claim)
    except SubmissionHeldError as exc:
        raise changed() from exc
    except (DownloadClientError, ProviderError, OSError) as exc:
        raise _unavailable() from exc
    if action == "cancel":
        await _cancel(db, row)
    await _commit(db, row, action)
    if action == "cancel":
        return TransferResult(download_id=did, action=action, state="cancelled")
    if row.state == DownloadState.FAILED:
        raise submission_failed()
    return TransferResult(
        download_id=did, action=action, state="unconfirmed" if is_submission_hold(row) else "sent"
    )
