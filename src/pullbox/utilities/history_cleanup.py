"""Keep rollback and recovery evidence out of routine utility history cleanup."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING

from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import delete, func, select

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.exceptions import NotFoundError, ValidationError
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication
from pullbox.models.library_conversion import LibraryConversion
from pullbox.models.operation_progress import OperationProgress, OperationProgressType
from pullbox.utilities import file_convert_receipts
from pullbox.utilities.db_check_undo import recoverable_checks
from pullbox.utilities.integrity_receipts import recoverable_integrity
from pullbox.utilities.job_outcomes import requires_attention
from pullbox.utilities.job_queue_state import (
    ROLLBACKABLE_STATES,
    TERMINAL_STATES,
    lock_utility_writes,
)
from pullbox.utilities.models import (
    ItemState,
    JobState,
    JobType,
    UtilityJob,
    UtilityJobItem,
    UtilityJobLog,
)
from pullbox.utilities.permission_recovery import recoverable_permissions

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class HistoryPolicy:
    reason: str = ""
    can_rollback: bool = False
    blocked: bool = False


async def _reserved_jobs(db: AsyncSession, jobs: Sequence[UtilityJob]) -> set[str]:
    """A terminal queue state does not release a conversion or publication reservation."""
    files = {j.id for j in jobs if j.job_type == JobType.FILE_METADATA}
    reserved: set[str] = set()
    if files:
        plans = await db.stream_scalars(
            select(ArchiveMetadataPublication.plan_json)
            .where(ArchiveMetadataPublication.active_path_key.is_not(None))
            .execution_options(yield_per=8)
        )
        async for raw in plans:
            try:
                plan = json.loads(raw)
            except ValueError:
                plan = None
            if not isinstance(plan, dict):
                reserved.update(files)
            elif (key := plan.get("metadata_job_id")) is not None:
                reserved.add(str(key))
    converts = [
        j.id for j in jobs if j.job_type in (JobType.FILE_CONVERT, JobType.MASS_CONVERT_PIPELINE)
    ]
    if converts:
        reserved.update(
            await db.scalars(
                select(UtilityJobItem.job_id)
                .join(
                    LibraryConversion,
                    func.replace(LibraryConversion.operation_id, "-", "") == UtilityJobItem.id,
                )
                .where(LibraryConversion.active.is_(True), UtilityJobItem.job_id.in_(converts))
            )
        )
    return reserved


async def history_policies(
    db: AsyncSession, jobs: Sequence[UtilityJob]
) -> dict[str, HistoryPolicy]:
    """Classify one bounded set for both the History actions and the deletion endpoints."""
    if not jobs:
        return {}
    ids = [job.id for job in jobs]
    active_parents = set()
    blocked_rollbacks = set()
    children = await db.execute(
        select(UtilityJob.parent_job_id, UtilityJob.state, UtilityJob.job_type).where(
            UtilityJob.parent_job_id.in_(ids)
        )
    )
    for parent, state, kind in children:
        if state not in TERMINAL_STATES:
            active_parents.add(parent)
        if kind == JobType.ROLLBACK and state not in (JobState.FAILED, JobState.CANCELLED):
            blocked_rollbacks.add(parent)

    receipts = {
        job.id
        for job in jobs
        if job.job_type
        in (JobType.MASS_RENAME, JobType.MASS_CONVERT_PIPELINE, JobType.EXPORT_LIBRARY)
    }
    for kind, recoverable in (
        (JobType.FILE_CONVERT, file_convert_receipts.recoverable),
        (JobType.DB_CHECK_CLEANUP, recoverable_checks),
        (JobType.INTEGRITY_CHECK, recoverable_integrity),
        (JobType.LIBRARY_PERMISSIONS, recoverable_permissions),
    ):
        receipts.update(await recoverable(db, [j.id for j in jobs if j.job_type == kind]))

    pending = await _reserved_jobs(db, jobs)
    unfinished: set[str] = set()
    failures: set[str] = set()
    items = await db.execute(
        select(UtilityJobItem.job_id, UtilityJobItem.state)
        .distinct()
        .where(
            UtilityJobItem.job_id.in_(ids),
            UtilityJobItem.state.in_(
                (
                    ItemState.IN_PROGRESS,
                    ItemState.ROLLBACK_FAILED,
                    ItemState.FAILED,
                    ItemState.PENDING,
                )
            ),
        )
    )
    for key, state in items:
        if state == ItemState.IN_PROGRESS:
            pending.add(key)
        elif state == ItemState.PENDING:
            unfinished.add(key)
        else:
            failures.add(key)

    policies = {}
    for job in jobs:
        if job.id in active_parents:
            policy = HistoryPolicy("An unfinished rollback needs this record.", blocked=True)
        elif (job.error_message or "").startswith("Held after database restore"):
            policy = HistoryPolicy("Review the database restore before cleanup.", blocked=True)
        elif job.id in pending:
            policy = HistoryPolicy("File recovery is still pending.", blocked=True)
        elif (
            job.state in ROLLBACKABLE_STATES
            and job.id in receipts
            and '"preview_kind"' not in (job.config or "")
            and job.id not in blocked_rollbacks
        ):
            policy = HistoryPolicy("Rollback is available.", can_rollback=True)
        elif (
            job.id in failures
            or (job.state == JobState.CANCELLED and job.warning_count and job.id in unfinished)
            or (
                job.state == JobState.FAILED
                and (job.error_message or job.job_type == JobType.ROLLBACK or job.id in receipts)
            )
            or (job.state == JobState.COMPLETED and requires_attention(job))
        ):
            policy = HistoryPolicy("This job has failures or items to review.")
        else:
            policy = HistoryPolicy()
        policies[job.id] = policy
    return policies


@dataclass(slots=True)
class CleanupScope:
    ids: list[str]
    protected: int
    reason: str
    revision: str

    def confirmation(self, actor_id: int, token: str | None = None) -> str:
        signer = URLSafeTimedSerializer(get_application_secret(), salt="utility-history-cleanup-v1")
        payload = [actor_id, self.revision]
        if token is None:
            return str(signer.dumps(payload))
        try:
            if signer.loads(token, max_age=600) == payload:
                return token
        except BadData:
            pass
        raise ValidationError("History changed or the preview expired. Review the selection again.")


async def cleanup_scope(
    db: AsyncSession, job_id: str | None, *, lock: bool = False
) -> CleanupScope:
    """Bulk cleanup never discards protected jobs. Only individual previews can do so."""
    query = select(UtilityJob).order_by(UtilityJob.id).execution_options(populate_existing=True)
    if job_id is None:
        query = query.where(UtilityJob.state.in_(TERMINAL_STATES))
    else:
        query = query.where(UtilityJob.id == job_id)
    if lock:
        await lock_utility_writes(db)
        query = query.with_for_update()
    digest = hashlib.sha256(json.dumps(job_id).encode())
    selected = []
    protected = 0
    reason = ""
    cursor = None
    while True:
        page = query.where(UtilityJob.id > cursor) if cursor is not None else query
        jobs = (await db.scalars(page.limit(250))).all()
        if not jobs:
            if job_id is not None:
                raise NotFoundError("UtilityJob", job_id)
            break
        if not jobs[0].is_terminal:
            raise ValidationError(f"Cannot delete job in state {jobs[0].state}.")
        policies = await history_policies(db, jobs)
        for job in jobs:
            policy = policies[job.id]
            if policy.reason:
                protected += 1
                if job_id is None:
                    continue
                if policy.blocked:
                    raise ValidationError(policy.reason)
                reason = policy.reason
            selected.append(job.id)
            digest.update(
                json.dumps(
                    [
                        job.id,
                        job.display_name,
                        job.state,
                        job.job_type,
                        job.parent_job_id,
                        job.completed_at,
                        job.completed_items,
                        job.failed_items,
                        job.skipped_items,
                        job.warning_count,
                        job.error_message,
                        reason,
                    ]
                ).encode()
            )
        if len(jobs) < 250:
            break
        cursor = jobs[-1].id
    if job_id is not None:
        # A receipt can be replaced without changing the counters on its parent.
        digest.update(jobs[0].config.encode())
        items = (
            select(UtilityJobItem.__table__)
            .where(UtilityJobItem.job_id == job_id)
            .order_by(UtilityJobItem.id)
        )
        if lock:
            items = items.with_for_update()
        rows = await db.stream(items.execution_options(yield_per=128))
        async for row in rows:
            digest.update(json.dumps(tuple(row)).encode())
    return CleanupScope(selected, protected, reason, digest.hexdigest())


async def remove_history(db: AsyncSession, scope: CleanupScope) -> None:
    for ids in batched(scope.ids, 250):
        await db.execute(
            delete(OperationProgress).where(
                OperationProgress.operation_type == OperationProgressType.UTILITY,
                OperationProgress.operation_key.in_(ids),
            )
        )
        await db.execute(delete(UtilityJobLog).where(UtilityJobLog.job_id.in_(ids)))
        await db.execute(delete(UtilityJobItem).where(UtilityJobItem.job_id.in_(ids)))
        await db.execute(delete(UtilityJob).where(UtilityJob.id.in_(ids)))
    await db.flush()
