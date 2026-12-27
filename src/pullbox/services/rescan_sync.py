"""Pass only changed managed registrations to the existing paired file writer."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import TYPE_CHECKING, Any, get_args
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import select

from pullbox.core.log_sanitizer import sanitize_log_string
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryRoot
from pullbox.models.series import Series
from pullbox.schemas.series_metadata_propagation import (
    PropagationField,
    PropagationPlan,
    PropagationTarget,
)
from pullbox.services.archive_metadata_publication import verified_source_digest
from pullbox.services.metadata_sync import enabled, managed_files
from pullbox.services.rescan_ownership import can_manage, governing_root, policy
from pullbox.services.series_metadata_propagation import KEY, series_key
from pullbox.utilities.base_executor import FinalizeResult, RuntimeLogEntry
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.archive_metadata_binding import ArchiveMetadataTarget


def follow_up_id(scan_id: str) -> str:
    # parent_job_id is reserved for rollback. Keep this association across restarts.
    return uuid5(NAMESPACE_URL, f"pullbox:rescan-sync:{scan_id}").hex


def _proof(root_id: int, folder: str, path: str, digest: str) -> str:
    return hashlib.sha256(json.dumps([root_id, folder, path, digest]).encode()).hexdigest()


async def sync_candidate(
    session: AsyncSession, series_id: int, item: dict[str, Any]
) -> dict[str, Any] | None:
    """The digest is granted at registration only for a verified managed addition or move."""
    if "managed_digest" not in item:
        return None
    row = (
        await session.execute(
            managed_files(series_id).where(
                Issue.id == item["issue_id"], Issue.status == IssueStatus.OWNED
            )
        )
    ).one_or_none()
    if not row:
        return None
    issue_id, number, file_id = row
    return PropagationTarget(
        issue_id=issue_id,
        file_id=file_id,
        label=f"Issue {number}",
        operation_id=uuid4().hex,
        rescan_key=_proof(
            item["root_id"], item["managed_folder"], item["file_path"], item["managed_digest"]
        ),
    ).model_dump(mode="json")


async def still_matches(
    session: AsyncSession, target: PropagationTarget, archive: ArchiveMetadataTarget
) -> bool:
    binding = archive.binding
    owner = (
        await session.execute(
            select(Series.path, Series.library_root_id)
            .join(Issue, Issue.series_id == Series.id)
            .where(Issue.id == target.issue_id, Issue.status == IssueStatus.OWNED)
        )
    ).one_or_none()
    if not owner or not owner.path or owner.library_root_id != binding.library_root_id:
        return False
    # The folder may have changed policy or gained a nested root since discovery.
    roots = [policy(root) for root in await session.scalars(select(LibraryRoot))]
    try:
        scope = await asyncio.to_thread(governing_root, archive.path, roots)
    except (ValueError, RuntimeError, OSError):
        return False
    if not await asyncio.to_thread(
        can_manage, archive.path, owner.path, owner.library_root_id, scope
    ):
        return False
    return target.rescan_key == _proof(
        binding.library_root_id,
        owner.path,
        binding.file_path,
        await verified_source_digest(archive),
    )


async def queue_follow_up(session: AsyncSession, job: UtilityJob, series_id: int) -> FinalizeResult:
    """Commit one bounded follow-up atomically with completion, including pre-pause items."""
    if job.state != JobState.COMPLETED or not await enabled(session):
        return FinalizeResult()
    states = await session.scalars(
        select(UtilityJobItem.after_state)
        .where(
            UtilityJobItem.job_id == job.id,
            UtilityJobItem.state == ItemState.COMPLETED,
        )
        .order_by(UtilityJobItem.item_index)
    )
    targets = tuple(
        PropagationTarget.model_validate(candidate)
        for state in states
        if state and (candidate := json.loads(state).get("sync_target"))
    )
    if not targets:
        return FinalizeResult()
    if len(targets) > 10000 or len({t.issue_id for t in targets}) != len(targets):
        return FinalizeResult(
            final_log_level="WARNING",
            error_message=(
                "Files were registered, but the sync list is too large or contains duplicate "
                "issues. Review the series files before refreshing metadata."
            ),
        )
    child_id = follow_up_id(job.id)
    plan = PropagationPlan(
        series_id=series_id,
        series_key=await series_key(session, series_id),
        mode="sync",
        fields=frozenset(get_args(PropagationField.__value__)),
        previous_xml={},
        refresh_paths=frozenset(),
        targets=targets,
    )
    title = sanitize_log_string(" ".join(job.display_name.removeprefix("Rescan: ").split())[:160])
    await JobQueueManager.create_job(
        session,
        JobType.FILE_METADATA,
        f"Synchronize rescan metadata: {title} (series {series_id})",
        {KEY: plan.model_dump(mode="json")},
        created_by=job.created_by,
        job_id=child_id,
    )
    return FinalizeResult(
        extra_logs=[
            RuntimeLogEntry(
                level="INFO",
                message=f"Queued metadata synchronization for {len(targets)} managed files.",
                extra={"related_job_id": child_id, "series_id": series_id, "phase": "files"},
            )
        ]
    )
