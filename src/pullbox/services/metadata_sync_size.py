"""Review a failed automatic synchronization of a single managed CBZ."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from pydantic import TypeAdapter
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.archive_metadata import MAX_METADATA_BYTES
from pullbox.core.file_safety import FileSafetyError, get_archive_size_limit_bytes
from pullbox.schemas.series_metadata_propagation import (
    PropagationPlan,
    PropagationTarget,
    SyncSibling,
    SyncSizeRequest,
    SyncSizeReview,
)
from pullbox.services.archive_metadata_binding import (
    ArchiveMetadataTarget,
    inspect_archive_metadata_target,
    read_archive_metadata_binding,
)
from pullbox.services.archive_metadata_writing import validate_metadata_archive_members
from pullbox.services.metadata_sync import enabled
from pullbox.services.series_metadata_propagation import latest_job, read_plan, series_key
from pullbox.utilities.models import ItemState, JobState, UtilityJobItem

STALE = "This size review is no longer current. Refresh metadata and review the file again."


def measure_cbz(path: Path, device: int, inode: int, limit: int) -> int | None:
    """Check the full directory even when the archive exceeds the normal limit."""
    if limit <= 0 or path.suffix.lower() != ".cbz":
        return None
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (info.st_dev, info.st_ino) != (device, inode):
            return None
        with ZipFile(stream) as archive:
            members = archive.infolist()
            expanded = sum(row.file_size for row in members)
            if not limit < expanded < 2**63 - 2 * MAX_METADATA_BYTES:
                return None
            validate_metadata_archive_members(members, expanded, block_dangerous=True)
            return expanded


def measure_size_review(
    target: ArchiveMetadataTarget, review_key: str, limit: int
) -> SyncSizeReview | None:
    """Read only the directory. Check every member, including those after the size stop."""
    try:
        target.check_unchanged()
        expanded = measure_cbz(target.path, target.fingerprint[0], target.fingerprint[1], limit)
        if expanded is None:
            return None
        target.check_unchanged()
        return SyncSizeReview(
            limit_bytes=limit,
            expanded_bytes=expanded,
            target_key=hashlib.sha256(
                TypeAdapter(ArchiveMetadataTarget).dump_json(target)
            ).hexdigest(),
            review_key=review_key,
        )
    except (BadZipFile, FileSafetyError, OSError, ValueError):
        return None


async def approved_sync_limit(
    review: SyncSizeReview, target: ArchiveMetadataTarget, review_key: str, limit: int
) -> int:
    # The file, library state and rendered pair must all still be the failed attempt's.
    if await asyncio.to_thread(measure_size_review, target, review_key, limit) != review:
        raise ValueError(STALE)
    return review.expanded_bytes + 2 * MAX_METADATA_BYTES


async def size_retry_plan(
    session: AsyncSession, series_id: int, request: SyncSizeRequest, *, remember: bool = False
) -> tuple[PropagationPlan, UtilityJobItem]:
    if request.include_rescan and not remember:
        raise ValueError(STALE)
    job = await latest_job(session, series_id)
    if (
        not job
        or job.id != request.job_id
        or job.state not in {JobState.FAILED, JobState.COMPLETED}
    ):
        raise ValueError(STALE)
    plan = read_plan(json.loads(job.config))
    if (
        plan.mode != "sync"
        or not await enabled(session)
        or plan.series_key != await series_key(session, series_id)
    ):
        raise ValueError(STALE)
    rows = (
        await session.execute(
            select(UtilityJobItem.id, UtilityJobItem.item_index)
            .where(
                UtilityJobItem.job_id == job.id, UtilityJobItem.operation == "series_propagation"
            )
            .order_by(UtilityJobItem.item_index)
        )
    ).all()
    if len(rows) != len(plan.targets):
        raise ValueError(STALE)
    items = list(plan.sync_siblings)
    for index, (item_id, item_index) in enumerate(rows):
        target = plan.targets[index]
        if item_index != index or target.file_id is None:
            raise ValueError(STALE)
        items.append(
            SyncSibling(
                rescan_key=target.rescan_key,
                item_id=item_id,
                file_id=target.file_id,
                issue_id=target.issue_id,
                label=target.label,
            )
        )
    selected = next((row for row in items if row.issue_id == request.issue_id), None)
    if selected is None:
        raise ValueError(STALE)
    item = await session.get(UtilityJobItem, selected.item_id)
    if item is None or item.state != ItemState.FAILED:
        raise ValueError(STALE)
    details = json.loads(item.after_state or "{}")
    if not details.get("size_review"):
        raise ValueError(STALE)
    review = SyncSizeReview.model_validate(details["size_review"])
    binding = await read_archive_metadata_binding(
        session, selected.file_id, expected_issue_id=selected.issue_id
    )
    if binding.metadata.series.local_id != series_id:
        raise ValueError(STALE)
    archive = await inspect_archive_metadata_target(binding)
    await approved_sync_limit(
        review, archive, review.review_key, await get_archive_size_limit_bytes(session)
    )
    retry = PropagationTarget(
        rescan_key=selected.rescan_key,
        issue_id=selected.issue_id,
        file_id=selected.file_id,
        label=selected.label,
        operation_id=uuid4().hex,
    )
    return plan.model_copy(
        update={
            "targets": (retry,),
            "size_approval": review,
            "remember_size": remember,
            "include_rescan": request.include_rescan,
            "sync_siblings": tuple(row for row in items if row != selected),
        }
    ), item


async def consume_size_review(session: AsyncSession, item: UtilityJobItem) -> None:
    """Claim once in the queue transaction, even if the child is later cancelled or deleted."""
    details = json.loads(item.after_state or "{}")
    details.pop("size_review")
    claimed = await session.scalar(
        update(UtilityJobItem)
        .where(
            UtilityJobItem.id == item.id,
            UtilityJobItem.state == ItemState.FAILED,
            UtilityJobItem.after_state == item.after_state,
        )
        .values(after_state=json.dumps(details))
        .returning(UtilityJobItem.id)
    )
    if claimed is None:
        raise ValueError(STALE)
