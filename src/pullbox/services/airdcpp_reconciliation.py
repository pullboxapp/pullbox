"""Batched authoritative AirDC++ queue-to-history convergence."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import PurePath
from typing import TYPE_CHECKING, Protocol

import structlog
from sqlalchemy import or_, select, update
from sqlalchemy.orm import aliased, joinedload

from pullbox.models.airdcpp import AirDcppAcquisition
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.providers.airdcpp.errors import AirDcppEntityNotFoundError, AirDcppError
from pullbox.services.airdcpp_recovery import (
    finish_queue_recovery,
    queue_failure_code,
    record_queue_recovery,
)
from pullbox.services.download_operation_progress import project_download_operation_progress
from pullbox.services.submission_guard import download_automation_allowed

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from pullbox.providers.airdcpp.contracts import (
        AirDcppQueueBundle,
        AirDcppQueueBundleAddInfo,
        AirDcppQueueFile,
    )
    from pullbox.services.airdcpp_search_cooldown import AirDcppCooldownReservation

_PAGE_SIZE = 100
_MAX_PAGES = 10
_MAX_PRE_ID_LOOKUPS = 10
_PROGRESS_WRITE_INTERVAL = timedelta(seconds=5)
logger = structlog.get_logger(__name__)
_TERMINAL_STATES = frozenset(
    {
        DownloadState.COMPLETED,
        DownloadState.IMPORTED,
        DownloadState.FAILED,
    }
)


class AirDcppReconciliationApi(Protocol):
    async def get_queue_bundles(
        self,
        *,
        start: int,
        count: int,
    ) -> list[AirDcppQueueBundle]: ...

    async def get_queue_files_by_tth(self, tth: str) -> list[AirDcppQueueFile]: ...

    async def download_search_result(
        self,
        instance_id: int,
        result_id: str,
        *,
        target_name: str,
        priority: int | None,
    ) -> AirDcppQueueBundleAddInfo: ...

    async def create_file_bundle(
        self,
        *,
        tth: str,
        size: int,
        target_name: str,
        priority: int | None,
    ) -> AirDcppQueueBundleAddInfo: ...

    async def remove_queue_bundle(self, bundle_id: int) -> None: ...

    async def search_queue_bundle(self, bundle_id: int) -> None: ...


class AirDcppReconciliationCooldown(Protocol):
    async def reserve(self, config_id: int) -> AirDcppCooldownReservation: ...


@dataclass(frozen=True, slots=True)
class AirDcppReconciliationResult:
    processed: int
    changed: int
    missing: int
    completed: int
    partial: bool
    pages: int


@dataclass(frozen=True, slots=True)
class _ActiveSnapshot:
    acquisition_id: int
    client_identity: str
    bundle_id: int | None
    client_state: str | None
    tth: str
    size_bytes: int
    target_name: str
    search_instance_id: int | None
    grouped_result_id: str | None
    result_expires_at: datetime | None
    retry_count: int
    max_retries: int
    next_retry_at: datetime | None
    queue_priority: int | None


@dataclass(frozen=True, slots=True)
class _RecoveredMutation:
    bundle_id: int
    client_state: str
    created_bundle: bool


class AirDcppReconciler:
    """Reconcile one exact client without retaining a DB transaction over I/O."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] | Callable[[], AsyncSession],
        *,
        cooldown: AirDcppReconciliationCooldown | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._cooldown = cooldown
        self._client_locks: dict[int, asyncio.Lock] = {}
        self._reconciliation_cursors: dict[int, int] = {}
        self._lookup_cursors: dict[int, int] = {}

    async def reconcile_client(
        self,
        client_config_id: int,
        api_client: AirDcppReconciliationApi,
    ) -> AirDcppReconciliationResult:
        lock = self._client_locks.setdefault(client_config_id, asyncio.Lock())
        async with lock:
            try:
                return await self._reconcile_client(client_config_id, api_client)
            except AirDcppError:
                await self.defer_unconfirmed_requests(client_config_id)
                raise

    async def _reconcile_client(
        self,
        client_config_id: int,
        api_client: AirDcppReconciliationApi,
    ) -> AirDcppReconciliationResult:
        await self._request_due_alternate(client_config_id, api_client)
        async with self._session_factory() as session:
            duplicate = aliased(AirDcppAcquisition)
            legacy_failed_owner = (
                (DownloadHistory.state == DownloadState.FAILED)
                & AirDcppAcquisition.bundle_id.is_not(None)
                & AirDcppAcquisition.client_state.in_(
                    ["download_error", "completion_validation_error"]
                )
                & select(duplicate.id)
                .where(
                    duplicate.client_state == "duplicate",
                    duplicate.client_identity == AirDcppAcquisition.client_identity,
                    duplicate.tth == AirDcppAcquisition.tth,
                    duplicate.size_bytes == AirDcppAcquisition.size_bytes,
                    duplicate.original_name == AirDcppAcquisition.original_name,
                    duplicate.route_snapshot["existing_bundle_owner_acquisition_id"].as_integer()
                    == AirDcppAcquisition.id,
                )
                .exists()
            )
            active_query = (
                select(AirDcppAcquisition)
                .join(DownloadHistory)
                .where(
                    AirDcppAcquisition.client_config_id == client_config_id,
                    DownloadHistory.imported_at.is_(None),
                    download_automation_allowed(),
                    or_(DownloadHistory.state.not_in(_TERMINAL_STATES), legacy_failed_owner),
                )
                .order_by(AirDcppAcquisition.id)
            )
            cursor = self._reconciliation_cursors.get(client_config_id, 0)
            rows = list(
                (
                    await session.execute(
                        active_query.where(AirDcppAcquisition.id > cursor).limit(_PAGE_SIZE)
                    )
                ).scalars()
            )
            if cursor > 0 and len(rows) < _PAGE_SIZE:
                rows.extend(
                    (
                        await session.execute(
                            active_query.where(AirDcppAcquisition.id <= cursor).limit(
                                _PAGE_SIZE - len(rows)
                            )
                        )
                    ).scalars()
                )
            if rows:
                self._reconciliation_cursors[client_config_id] = rows[-1].id
            else:
                self._reconciliation_cursors.pop(client_config_id, None)
            snapshots = tuple(
                _ActiveSnapshot(
                    row.id,
                    row.client_identity,
                    row.bundle_id,
                    row.client_state,
                    row.tth,
                    row.size_bytes,
                    row.original_name,
                    row.search_instance_id,
                    row.grouped_result_id,
                    row.result_expires_at,
                    row.retry_count,
                    row.max_retries,
                    row.next_retry_at,
                    _queue_priority(row.route_snapshot),
                )
                for row in rows
            )
            await session.commit()
        if not snapshots:
            return AirDcppReconciliationResult(0, 0, 0, 0, False, 0)

        adopted: dict[int, AirDcppQueueFile] = {}
        recovered: dict[int, _RecoveredMutation] = {}
        retry_failures: dict[int, str] = {}
        recovery_required: dict[int, str] = {}
        stale_recovered_bundles: set[tuple[str, int]] = set()
        pre_id = [snapshot for snapshot in snapshots if snapshot.bundle_id is None]
        cursor = self._lookup_cursors.get(client_config_id, 0)
        pre_id.sort(key=lambda item: (item.acquisition_id <= cursor, item.acquisition_id))
        lookup_batch = pre_id[:_MAX_PRE_ID_LOOKUPS]
        if lookup_batch:
            self._lookup_cursors[client_config_id] = lookup_batch[-1].acquisition_id
        now = datetime.now(UTC)
        for snapshot in lookup_batch:
            if snapshot.client_state == "recovery_check_pending" and not _pre_id_retry_due(
                snapshot, now=now
            ):
                continue
            try:
                files = await api_client.get_queue_files_by_tth(snapshot.tth)
            except AirDcppError:
                if _pre_id_retry_due(snapshot, now=now):
                    recovery_required[snapshot.acquisition_id] = "queue_lookup_failed"
                continue
            exact = [
                item
                for item in files
                if item.tth == snapshot.tth
                and item.size == snapshot.size_bytes
                and PurePath(item.target.get_secret_value().replace("\\", "/")).name
                == snapshot.target_name
            ]
            bundle_ids = {item.bundle_id for item in exact}
            if len(bundle_ids) == 1:
                adopted[snapshot.acquisition_id] = exact[0]
                continue
            if not _pre_id_retry_due(snapshot, now=now):
                continue
            if files:
                recovery_required[snapshot.acquisition_id] = "queue_identity_ambiguous"
                continue
            if snapshot.client_state in {
                "mutation_pending",
                "retry_mutation_pending",
                "recovery_check_pending",
            }:
                recovery_required[snapshot.acquisition_id] = "queue_request_unconfirmed"
                continue
            try:
                recovered[snapshot.acquisition_id] = await _retry_pre_id_mutation(
                    api_client,
                    snapshot,
                    now=now,
                )
            except AirDcppError as exc:
                retry_failures[snapshot.acquisition_id] = exc.code

        bundles: dict[int, AirDcppQueueBundle] = {}
        pages = 0
        complete_snapshot = False
        for page_index in range(_MAX_PAGES):
            page = await api_client.get_queue_bundles(
                start=page_index * _PAGE_SIZE,
                count=_PAGE_SIZE,
            )
            pages += 1
            for page_bundle in page:
                bundles[page_bundle.id] = page_bundle
            if len(page) < _PAGE_SIZE:
                complete_snapshot = True
                break

        changed = 0
        missing = 0
        completed = 0
        async with self._session_factory() as session:
            result = await session.execute(
                select(AirDcppAcquisition)
                .options(joinedload(AirDcppAcquisition.download_history))
                .where(AirDcppAcquisition.id.in_(snapshot.acquisition_id for snapshot in snapshots))
            )
            acquisitions = {item.id: item for item in result.unique().scalars()}
            ownership_candidates = {
                (snapshot.client_identity, adopted[snapshot.acquisition_id].bundle_id)
                for snapshot in snapshots
                if snapshot.acquisition_id in adopted
            }
            ownership_candidates.update(
                (snapshot.client_identity, recovered[snapshot.acquisition_id].bundle_id)
                for snapshot in snapshots
                if snapshot.acquisition_id in recovered
                and not recovered[snapshot.acquisition_id].created_bundle
            )
            existing_bundle_owners: dict[tuple[str, int], int] = {}
            if ownership_candidates:
                owner_identities = tuple(
                    {identity for identity, _bundle_id in ownership_candidates}
                )
                owner_bundle_ids = tuple(
                    {bundle_id for _identity, bundle_id in ownership_candidates}
                )
                owner_rows = await session.execute(
                    select(
                        AirDcppAcquisition.client_identity,
                        AirDcppAcquisition.bundle_id,
                        AirDcppAcquisition.id,
                    ).where(
                        AirDcppAcquisition.client_identity.in_(owner_identities),
                        AirDcppAcquisition.bundle_id.in_(owner_bundle_ids),
                    )
                )
                existing_bundle_owners = {
                    (identity, bundle_id): owner_id
                    for identity, bundle_id, owner_id in owner_rows
                    if bundle_id is not None
                }
            for snapshot in snapshots:
                acquisition = acquisitions.get(snapshot.acquisition_id)
                if acquisition is None:
                    continue
                bundle = bundles.get(snapshot.bundle_id) if snapshot.bundle_id else None
                if bundle is not None:
                    if snapshot.client_state == "recovery_check_pending" and not _pre_id_retry_due(
                        snapshot, now=now
                    ):
                        continue
                    legacy_failed = (
                        acquisition.client_state == snapshot.client_state
                        and snapshot.client_state
                        in {"download_error", "completion_validation_error"}
                        and acquisition.bundle_id == snapshot.bundle_id
                        and acquisition.download_history.state is DownloadState.FAILED
                        and acquisition.download_history.imported_at is None
                    )
                    if acquisition.download_history.state in _TERMINAL_STATES and not legacy_failed:
                        continue
                    was_completed = (
                        DownloadState(acquisition.download_history.state) is DownloadState.COMPLETED
                    )
                    changed += int(apply_airdcpp_bundle(acquisition, bundle, at=now))
                    completed += int(
                        not was_completed
                        and acquisition.download_history.state is DownloadState.COMPLETED
                    )
                    if (
                        acquisition.download_history.state is DownloadState.FAILED
                        and acquisition.download_history.imported_at is None
                        and (
                            legacy_failed
                            or acquisition.client_state
                            in {"download_error", "completion_validation_error"}
                        )
                    ):
                        await record_queue_recovery(
                            session, acquisition, code=queue_failure_code(bundle), at=now
                        )
                        duplicates = (
                            await session.scalars(
                                select(AirDcppAcquisition)
                                .options(joinedload(AirDcppAcquisition.download_history))
                                .where(
                                    AirDcppAcquisition.client_state == "duplicate",
                                    AirDcppAcquisition.route_snapshot[
                                        "existing_bundle_owner_acquisition_id"
                                    ].as_integer()
                                    == acquisition.id,
                                )
                            )
                        ).all()
                        for duplicate_request in duplicates:
                            await project_download_operation_progress(
                                session, duplicate_request.download_history
                            )
                elif snapshot.acquisition_id in adopted:
                    adopted_file = adopted[snapshot.acquisition_id]
                    if _active_snapshot_is_current(acquisition, snapshot):
                        owner_id = existing_bundle_owners.get(
                            (snapshot.client_identity, adopted_file.bundle_id)
                        )
                        if owner_id is not None and owner_id != acquisition.id:
                            changed += int(
                                _apply_existing_bundle_owner(
                                    acquisition,
                                    owner_acquisition_id=owner_id,
                                    at=now,
                                )
                            )
                        else:
                            changed += int(
                                _apply_adopted_file(
                                    acquisition,
                                    adopted_file,
                                    at=now,
                                )
                            )
                elif snapshot.acquisition_id in recovered:
                    recovered_mutation = recovered[snapshot.acquisition_id]
                    if _active_snapshot_is_current(acquisition, snapshot):
                        owner_id = existing_bundle_owners.get(
                            (snapshot.client_identity, recovered_mutation.bundle_id)
                        )
                        if owner_id is not None and owner_id != acquisition.id:
                            changed += int(
                                _apply_existing_bundle_owner(
                                    acquisition,
                                    owner_acquisition_id=owner_id,
                                    at=now,
                                )
                            )
                        else:
                            changed += int(
                                _apply_recovered_mutation(
                                    acquisition,
                                    recovered_mutation,
                                    at=now,
                                )
                            )
                    elif _stale_recovery_requires_cleanup(acquisition, recovered_mutation):
                        stale_recovered_bundles.add(
                            (snapshot.client_identity, recovered_mutation.bundle_id)
                        )
                elif snapshot.acquisition_id in recovery_required:
                    if _active_snapshot_is_current(acquisition, snapshot):
                        await record_queue_recovery(
                            session,
                            acquisition,
                            code=recovery_required[snapshot.acquisition_id],
                            at=now,
                        )
                        changed += 1
                elif snapshot.acquisition_id in retry_failures:
                    if _active_snapshot_is_current(acquisition, snapshot):
                        changed += int(
                            _apply_pre_id_retry_failure(
                                acquisition,
                                error_code=retry_failures[snapshot.acquisition_id],
                                at=now,
                            )
                        )
                elif (
                    snapshot.bundle_id is not None
                    and complete_snapshot
                    and _missing_bundle_state_is_actionable(snapshot, now=now)
                    and _active_snapshot_is_current(acquisition, snapshot)
                ):
                    missing += 1
                    changed += int(_apply_missing_bundle(acquisition, at=now))
                await project_download_operation_progress(
                    session,
                    acquisition.download_history,
                    _shared_progress_snapshot(acquisition),
                )
                if (
                    snapshot.client_state == "recovery_check_pending"
                    and acquisition.bundle_id is not None
                    and acquisition.client_state
                    not in {"recovery_check_pending", "recovery_required"}
                ):
                    await finish_queue_recovery(session, acquisition.download_history_id)
            await session.commit()

        for client_identity, bundle_id in stale_recovered_bundles:
            async with self._session_factory() as session:
                owner_id = await session.scalar(
                    select(AirDcppAcquisition.id)
                    .where(
                        AirDcppAcquisition.client_identity == client_identity,
                        AirDcppAcquisition.bundle_id == bundle_id,
                    )
                    .limit(1)
                )
            if owner_id is not None:
                logger.info(
                    "airdcpp_stale_recovery_cleanup_skipped_owned_bundle",
                    bundle_id=bundle_id,
                    owner_acquisition_id=owner_id,
                )
                continue
            try:
                await api_client.remove_queue_bundle(bundle_id)
            except AirDcppEntityNotFoundError:
                pass
            except AirDcppError as exc:
                logger.warning(
                    "airdcpp_stale_recovery_cleanup_failed",
                    bundle_id=bundle_id,
                    error_code=exc.code,
                )

        return AirDcppReconciliationResult(
            processed=len(snapshots),
            changed=changed,
            missing=missing,
            completed=completed,
            partial=not complete_snapshot,
            pages=pages,
        )

    async def defer_unconfirmed_requests(self, client_config_id: int) -> int:
        """Retain overdue unconfirmed work for review when the client is unavailable."""
        now = datetime.now(UTC)
        changed = 0
        async with self._session_factory() as session:
            acquisitions = (
                await session.scalars(
                    select(AirDcppAcquisition)
                    .options(joinedload(AirDcppAcquisition.download_history))
                    .join(DownloadHistory)
                    .where(
                        AirDcppAcquisition.client_config_id == client_config_id,
                        AirDcppAcquisition.bundle_id.is_(None),
                        AirDcppAcquisition.client_state.in_(
                            [
                                "mutation_pending",
                                "reconcile_pending",
                                "retry_mutation_pending",
                                "recovery_check_pending",
                            ]
                        ),
                        AirDcppAcquisition.next_retry_at <= now,
                        DownloadHistory.state.not_in(_TERMINAL_STATES),
                        download_automation_allowed(),
                        DownloadHistory.imported_at.is_(None),
                    )
                    .order_by(AirDcppAcquisition.id)
                    .limit(_PAGE_SIZE)
                )
            ).all()
            for acquisition in acquisitions:
                claimed = await session.scalar(
                    update(AirDcppAcquisition)
                    .where(
                        AirDcppAcquisition.id == acquisition.id,
                        AirDcppAcquisition.bundle_id.is_(None),
                        AirDcppAcquisition.client_state == acquisition.client_state,
                        AirDcppAcquisition.next_retry_at == acquisition.next_retry_at,
                        AirDcppAcquisition.download_history.has(
                            DownloadHistory.state.not_in(_TERMINAL_STATES)
                        ),
                    )
                    .values(client_state="recovery_required")
                    .returning(AirDcppAcquisition.id)
                )
                if claimed is None:
                    continue
                await record_queue_recovery(
                    session, acquisition, code="queue_lookup_failed", at=now
                )
                await project_download_operation_progress(session, acquisition.download_history)
                changed += 1
            await session.commit()
        return changed

    async def _request_due_alternate(
        self,
        client_config_id: int,
        api_client: AirDcppReconciliationApi,
    ) -> None:
        if self._cooldown is None:
            return
        now = datetime.now(UTC)
        async with self._session_factory() as session:
            pending = (
                await session.execute(
                    select(AirDcppAcquisition)
                    .where(
                        AirDcppAcquisition.client_config_id == client_config_id,
                        AirDcppAcquisition.client_state == "source_search_pending",
                        AirDcppAcquisition.download_history.has(download_automation_allowed()),
                        AirDcppAcquisition.bundle_id.is_not(None),
                        or_(
                            AirDcppAcquisition.next_retry_at.is_(None),
                            AirDcppAcquisition.next_retry_at <= now,
                        ),
                    )
                    .order_by(AirDcppAcquisition.id)
                    .limit(1)
                )
            ).scalar_one_or_none()
            pending_id = pending.id if pending is not None else None
            bundle_id = pending.bundle_id if pending is not None else None
            await session.commit()
        if pending_id is None or bundle_id is None:
            return

        reservation = await self._cooldown.reserve(client_config_id)
        if not reservation.granted:
            async with self._session_factory() as session:
                current = await session.get(AirDcppAcquisition, pending_id)
                if current is not None and current.client_state == "source_search_pending":
                    current.next_retry_at = reservation.next_allowed_at
                    await session.commit()
            return

        try:
            await api_client.search_queue_bundle(bundle_id)
        except Exception:
            async with self._session_factory() as session:
                current = await session.get(AirDcppAcquisition, pending_id)
                if current is not None and current.client_state == "source_search_pending":
                    current.reconciliation_error = "alternate_search_failed"
                    await session.commit()
            return
        async with self._session_factory() as session:
            current = await session.get(AirDcppAcquisition, pending_id)
            if current is not None:
                current.client_state = "source_search_requested"
                current.next_retry_at = None
                current.last_event_at = now
                current.reconciliation_error = None
                await session.commit()


def _queue_priority(route_snapshot: dict[str, object] | None) -> int | None:
    value = (route_snapshot or {}).get("queue_priority")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _pre_id_retry_due(snapshot: _ActiveSnapshot, *, now: datetime) -> bool:
    if snapshot.client_state == "reconcile_pending":
        return snapshot.next_retry_at is None or snapshot.next_retry_at <= now
    if snapshot.client_state in {
        "mutation_pending",
        "retry_mutation_pending",
        "recovery_check_pending",
    }:
        return snapshot.next_retry_at is not None and snapshot.next_retry_at <= now
    return False


def _active_snapshot_is_current(
    acquisition: AirDcppAcquisition,
    snapshot: _ActiveSnapshot,
) -> bool:
    history = acquisition.download_history
    return (
        DownloadState(history.state) not in _TERMINAL_STATES
        and acquisition.bundle_id == snapshot.bundle_id
        and acquisition.client_state == snapshot.client_state
        and acquisition.retry_count == snapshot.retry_count
        and acquisition.next_retry_at == snapshot.next_retry_at
    )


def _stale_recovery_requires_cleanup(
    acquisition: AirDcppAcquisition,
    recovered: _RecoveredMutation,
) -> bool:
    history = acquisition.download_history
    return recovered.created_bundle and (
        DownloadState(history.state) in _TERMINAL_STATES
        or acquisition.bundle_id != recovered.bundle_id
    )


def _missing_bundle_state_is_actionable(
    snapshot: _ActiveSnapshot,
    *,
    now: datetime,
) -> bool:
    if snapshot.client_state != "retry_mutation_pending":
        return True
    return snapshot.next_retry_at is not None and snapshot.next_retry_at <= now


async def _retry_pre_id_mutation(
    api_client: AirDcppReconciliationApi,
    snapshot: _ActiveSnapshot,
    *,
    now: datetime,
) -> _RecoveredMutation:
    search_instance_id = snapshot.search_instance_id
    grouped_result_id = snapshot.grouped_result_id
    route_is_live = (
        search_instance_id is not None
        and grouped_result_id is not None
        and snapshot.result_expires_at is not None
        and snapshot.result_expires_at > now
    )
    if route_is_live:
        assert search_instance_id is not None and grouped_result_id is not None
        try:
            added = await api_client.download_search_result(
                search_instance_id,
                grouped_result_id,
                target_name=snapshot.target_name,
                priority=snapshot.queue_priority,
            )
        except AirDcppEntityNotFoundError:
            pass
        else:
            return _RecoveredMutation(
                bundle_id=added.id,
                client_state="queued",
                created_bundle=not added.merged,
            )

    added = await api_client.create_file_bundle(
        tth=snapshot.tth,
        size=snapshot.size_bytes,
        target_name=snapshot.target_name,
        priority=snapshot.queue_priority,
    )
    return _RecoveredMutation(
        bundle_id=added.id,
        client_state="source_search_pending",
        created_bundle=not added.merged,
    )


def _apply_recovered_mutation(
    acquisition: AirDcppAcquisition,
    recovered: _RecoveredMutation,
    *,
    at: datetime,
) -> bool:
    history = acquisition.download_history
    acquisition.bundle_id = recovered.bundle_id
    acquisition.client_state = recovered.client_state
    acquisition.remote_target = None
    acquisition.retry_count = 0
    acquisition.next_retry_at = at if recovered.client_state == "source_search_pending" else None
    acquisition.last_reconciled_at = at
    acquisition.reconciliation_error = None
    history.external_id = f"airdcpp:{acquisition.client_config_id}:bundle:{recovered.bundle_id}"
    history.state = DownloadState.SENT
    history.retry_count = 0
    history.next_retry_at = None
    history.error_message = None
    history.completed_at = None
    return True


def _apply_existing_bundle_owner(
    acquisition: AirDcppAcquisition,
    *,
    owner_acquisition_id: int,
    at: datetime,
) -> bool:
    history = acquisition.download_history
    route_snapshot = dict(acquisition.route_snapshot or {})
    route_snapshot["existing_bundle_owner_acquisition_id"] = owner_acquisition_id
    acquisition.route_snapshot = route_snapshot
    acquisition.client_state = "duplicate"
    acquisition.next_retry_at = None
    acquisition.last_reconciled_at = at
    acquisition.reconciliation_error = "queue_bundle_already_owned"
    history.state = DownloadState.FAILED
    history.next_retry_at = None
    history.completed_at = at
    history.error_message = "AirDC++ merged this request into an existing Pullbox download."
    return True


def _apply_pre_id_retry_failure(
    acquisition: AirDcppAcquisition,
    *,
    error_code: str,
    at: datetime,
) -> bool:
    history = acquisition.download_history
    acquisition.retry_count = min(acquisition.retry_count + 1, acquisition.max_retries)
    acquisition.last_reconciled_at = at
    route_snapshot = dict(acquisition.route_snapshot or {})
    route_snapshot["last_queue_mutation_error"] = error_code
    acquisition.route_snapshot = route_snapshot
    history.retry_count = acquisition.retry_count

    if acquisition.retry_count >= acquisition.max_retries:
        acquisition.client_state = "missing"
        acquisition.next_retry_at = None
        acquisition.reconciliation_error = "queue_mutation_failed"
        history.state = DownloadState.FAILED
        history.next_retry_at = None
        history.completed_at = at
        history.error_message = (
            "AirDC++ could not create the queue item after bounded recovery attempts."
        )
        return True

    next_retry_at = at + timedelta(seconds=30)
    acquisition.client_state = "reconcile_pending"
    acquisition.next_retry_at = next_retry_at
    acquisition.reconciliation_error = error_code
    history.state = DownloadState.RETRY_PENDING
    history.next_retry_at = next_retry_at
    history.error_message = "Waiting to retry the AirDC++ queue request."
    return True


def apply_airdcpp_bundle(
    acquisition: AirDcppAcquisition,
    bundle: AirDcppQueueBundle,
    *,
    at: datetime,
) -> bool:
    """Apply one REST or event observation with monotonic terminal semantics."""
    history = acquisition.download_history
    current = DownloadState(history.state)
    next_state = current
    next_error = history.error_message
    if history.imported_at is None and current not in _TERMINAL_STATES:
        next_state = _download_state(bundle)
        next_error = _failure_summary(bundle) if next_state is DownloadState.FAILED else None
    remote_target = bundle.target.get_secret_value()
    observation_changed = (
        current is not next_state
        or acquisition.client_state != bundle.status.id
        or acquisition.remote_target != remote_target
        or history.error_message != next_error
    )
    last_reconciled_at = acquisition.last_reconciled_at
    progress_due = last_reconciled_at is None or at - last_reconciled_at >= _PROGRESS_WRITE_INTERVAL
    if not observation_changed and not progress_due:
        return False

    acquisition.client_state = bundle.status.id
    acquisition.remote_target = remote_target
    route_snapshot = dict(acquisition.route_snapshot or {})
    route_snapshot["queue"] = {
        "version": 1,
        "downloaded_bytes": bundle.downloaded_bytes,
        "size_bytes": bundle.size,
        "speed_bytes": bundle.speed,
        "eta_seconds": bundle.seconds_left,
        "status_id": bundle.status.id,
        "sources_online": bundle.sources.online,
        "sources_total": bundle.sources.total,
    }
    acquisition.route_snapshot = route_snapshot
    acquisition.last_reconciled_at = at
    acquisition.reconciliation_error = None
    history.file_size = bundle.size

    if history.imported_at is None and current not in _TERMINAL_STATES:
        history.state = next_state
        if next_state is DownloadState.COMPLETED:
            history.completed_at = history.completed_at or at
            history.downloaded_path = remote_target
        history.error_message = next_error
    return True


def _shared_progress_snapshot(acquisition: AirDcppAcquisition) -> dict[str, object]:
    queue = (acquisition.route_snapshot or {}).get("queue")
    if not isinstance(queue, dict):
        return {
            "client_state": (acquisition.client_state or "queued").replace("_", " ").title(),
            "source_label": "AirDC++",
            "is_indeterminate": True,
        }
    size = queue.get("size_bytes")
    transferred = queue.get("downloaded_bytes")
    size_bytes = int(size) if isinstance(size, int | float) and size > 0 else None
    transferred_bytes = (
        int(transferred) if isinstance(transferred, int | float) and transferred >= 0 else None
    )
    if transferred_bytes is not None and size_bytes is not None:
        transferred_bytes = min(transferred_bytes, size_bytes)
    progress = (
        min(transferred_bytes / size_bytes, 1.0)
        if transferred_bytes is not None and size_bytes is not None
        else None
    )
    status_id = queue.get("status_id")
    client_state = (
        status_id.replace("_", " ").title()
        if isinstance(status_id, str) and status_id
        else (acquisition.client_state or "queued").replace("_", " ").title()
    )
    return {
        "progress": progress,
        "speed_bytes": queue.get("speed_bytes"),
        "eta_seconds": queue.get("eta_seconds"),
        "size_bytes": size_bytes,
        "bytes_transferred": transferred_bytes,
        "client_state": client_state,
        "source_label": "AirDC++",
        "is_indeterminate": progress is None,
    }


def _download_state(bundle: AirDcppQueueBundle) -> DownloadState:
    status = bundle.status
    if status.completed or status.id in {"completed", "shared"}:
        return DownloadState.COMPLETED
    if status.failed or status.id in {"download_error", "completion_validation_error"}:
        return DownloadState.FAILED
    if status.downloaded or status.id in {
        "downloaded",
        "completion_validation_running",
        "recheck",
    }:
        return DownloadState.FINALIZING
    if bundle.priority.id == -1:
        return DownloadState.PAUSED
    if bundle.downloaded_bytes > 0:
        return DownloadState.DOWNLOADING
    return DownloadState.SENT


def _failure_summary(bundle: AirDcppQueueBundle) -> str:
    if bundle.status.id == "completion_validation_error":
        return "AirDC++ completion validation failed."
    return "AirDC++ reported a fatal download error."


def _apply_missing_bundle(acquisition: AirDcppAcquisition, *, at: datetime) -> bool:
    history = acquisition.download_history
    acquisition.last_reconciled_at = at
    if history.imported_at is not None or history.state in {
        DownloadState.IMPORTED,
        DownloadState.FAILED,
    }:
        return False
    acquisition.client_state = "missing"
    acquisition.reconciliation_error = "external_bundle_missing"
    history.state = DownloadState.FAILED
    history.completed_at = at
    history.error_message = "The AirDC++ queue item was removed outside Pullbox."
    return True


def _apply_adopted_file(
    acquisition: AirDcppAcquisition,
    queue_file: AirDcppQueueFile,
    *,
    at: datetime,
) -> bool:
    """Adopt only an exact TTH/size/target match after a pre-ID restart."""
    history = acquisition.download_history
    acquisition.bundle_id = queue_file.bundle_id
    acquisition.client_state = queue_file.status.id
    acquisition.next_retry_at = None
    acquisition.remote_target = queue_file.target.get_secret_value()
    acquisition.last_reconciled_at = at
    acquisition.reconciliation_error = None
    history.external_id = f"airdcpp:{acquisition.client_config_id}:bundle:{queue_file.bundle_id}"
    if history.imported_at is None and history.state not in _TERMINAL_STATES:
        history.state = DownloadState.SENT
        history.completed_at = None
        history.next_retry_at = None
        history.error_message = None
    return True
