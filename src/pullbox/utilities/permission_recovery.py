"""Durable evidence for permission changes, rollback and interrupted utility jobs."""

from __future__ import annotations

import asyncio
import json
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from pullbox.core.library_permissions import format_mode
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem
from pullbox.utilities.permission_plan import fingerprint, load_permission_scope, target_owner

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


NO_RECEIPT = (
    "No verified permission changes are available to undo. Review Library Permissions again."
)
CHANGED = (
    "The file, mode or library ownership changed after apply. Review Library Permissions again."
)


def unpack(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _valid_identity(identity: Any) -> bool:
    return (
        isinstance(identity, list) and len(identity) == 9 and all(type(n) is int for n in identity)
    )


def same_object(before: Any, after: Any) -> bool:
    """chmod changes permission bits and ctime, but not type, inode, size or mtime."""
    return (
        _valid_identity(before)
        and _valid_identity(after)
        and before[:2] == after[:2]
        and stat.S_IFMT(before[2]) == stat.S_IFMT(after[2])
        and before[3:6] == after[3:6]
        and before[7:] == after[7:]
    )


def undo_plan(path: str | None, raw_before: Any, raw_after: Any) -> dict[str, Any] | None:
    before, after = unpack(raw_before), unpack(raw_after)
    old, new = before.get("identity"), after.get("identity")
    if (
        not path
        or before.get("file_path") != path
        or after.get("path") != path
        or before.get("operation") != "permission_apply"
        or after.get("action") != "applied"
        or old is None
        or new is None
        or not same_object(old, new)
        or not before.get("owner")
        or before.get("target_kind") not in ("file", "folder")
        or before["target_kind"] != after.get("target_kind")
        or format_mode(old[2]) != before.get("previous_mode")
        or format_mode(new[2]) != before.get("requested_mode")
        or after.get("resulting_mode") != before["requested_mode"]
        or after.get("requested_mode") != before["requested_mode"]
        or after.get("previous_mode") != before["previous_mode"]
        or before["previous_mode"] == before["requested_mode"]
        or (old[2] | new[2]) & 0o7000
    ):
        return None
    return dict(
        file_path=path,
        identity=new,
        previous_mode=before["requested_mode"],
        requested_mode=before["previous_mode"],
        target_kind=before["target_kind"],
        owner=before["owner"],
        operation="rollback_permission_apply",
    )


async def recoverable_permissions(db: AsyncSession, job_ids: list[str]) -> set[str]:
    if not job_ids:
        return set()
    item = UtilityJobItem
    rows = await db.stream(
        select(item.job_id, item.file_path, item.before_state, item.after_state)
        .where(
            item.job_id.in_(job_ids),
            item.state == ItemState.COMPLETED,
            item.operation == "permission_apply",
        )
        .execution_options(yield_per=256)
    )
    ready = set()
    incomplete = set()
    async for job_id, path, before, after in rows:
        if undo_plan(path, before, after):
            ready.add(job_id)
        else:
            incomplete.add(job_id)
    return ready - incomplete


def current_identity(path: Path) -> list[int] | None:
    try:
        if not path.is_absolute() or path.resolve() != path:
            return None
        return fingerprint(path.lstat())
    except (OSError, RuntimeError):
        return None


async def checkpoint(
    db: AsyncSession, item_id: str, plan: dict[str, Any], *, source: UtilityJobItem | None = None
) -> bool:
    """Record a verified intent before chmod; never treat a mere queue lease as a write."""
    item = await db.get(UtilityJobItem, item_id)
    if (
        item is None
        or item.state != ItemState.IN_PROGRESS
        or not item.file_path
        or item.file_path != plan["file_path"]
        or item.operation != plan["operation"]
        or await asyncio.to_thread(current_identity, Path(item.file_path)) != plan["identity"]
    ):
        return False
    if source:
        child = await db.get(UtilityJob, item.job_id)
        if not child or child.job_type != JobType.ROLLBACK or child.parent_job_id != source.job_id:
            return False
    item.after_state = json.dumps(
        {"permission_intent": plan, "source_id": source.id if source else None}
    )
    await db.commit()
    return True


async def record_observed(db: AsyncSession, item_id: str, identity: list[int]) -> None:
    """Save the observed ctime before the queue commits the batch result."""
    item = await db.get(UtilityJobItem, item_id)
    if item and item.state == ItemState.IN_PROGRESS:
        pending = unpack(item.after_state)
        if pending.get("permission_intent"):
            item.after_state = json.dumps(dict(pending, observed=identity))
            await db.commit()


async def mark_restored(db: AsyncSession, source_id: str, parent_id: str, path: str) -> None:
    source = await db.get(UtilityJobItem, source_id)
    if (
        not source
        or source.job_id != parent_id
        or source.file_path != path
        or source.state != ItemState.COMPLETED
        or source.operation != "permission_apply"
    ):
        raise ValueError(NO_RECEIPT)
    source.state = ItemState.ROLLED_BACK


async def verify_completion(db: AsyncSession, job: UtilityJob, parent: UtilityJob) -> None:
    restored = await db.scalar(
        select(func.count())
        .select_from(UtilityJobItem)
        .where(
            UtilityJobItem.job_id == parent.id,
            UtilityJobItem.operation == "permission_apply",
            UtilityJobItem.state == ItemState.ROLLED_BACK,
        )
    )
    if (
        not restored
        or restored != parent.completed_items
        or not job.total_items
        or job.completed_items != job.total_items
        or job.failed_items
        or job.skipped_items
        or parent.state not in {JobState.COMPLETED, JobState.CANCELLED}
        or unpack(job.config).get("parent_job_id") != parent.id
    ):
        raise ValueError(NO_RECEIPT)


async def recover_permissions(db: AsyncSession, job: UtilityJob) -> None:
    """Account for an interrupted chmod without writing to the filesystem on startup."""
    reverse = job.job_type == JobType.ROLLBACK
    original = await db.get(UtilityJob, job.parent_job_id) if reverse and job.parent_job_id else job
    if not original or original.job_type != JobType.LIBRARY_PERMISSIONS:
        return
    config = unpack(original.config)
    if config.get("run_mode") != "apply":
        return
    rows = await db.scalars(
        select(UtilityJobItem).where(
            UtilityJobItem.job_id == job.id, UtilityJobItem.state == ItemState.IN_PROGRESS
        )
    )
    for item in rows:
        pending = unpack(item.after_state)
        plan = unpack(pending.get("permission_intent"))
        if not item.file_path or not plan or plan.get("file_path") != item.file_path:
            continue
        path = Path(item.file_path)
        before = plan.get("identity")
        current = await asyncio.to_thread(current_identity, path)
        if current == before and "observed" not in pending:
            # No change was observed. The normal queue may retry after a manual resume.
            item.after_state = "{}"
            continue
        scope = await load_permission_scope(
            db, target=path, is_file=plan.get("target_kind") == "file"
        )
        source_id = pending.get("source_id")
        if not isinstance(source_id, str):
            source_id = ""
        if reverse:
            source = await db.get(UtilityJobItem, source_id) if source_id else None
            verified = bool(
                source
                and source.job_id == original.id
                and source.state == ItemState.COMPLETED
                and source.operation == "permission_apply"
                and source.file_path == item.file_path
                and plan == undo_plan(source.file_path, source.before_state, source.after_state)
            )
        else:
            verified = (
                plan == dict(unpack(item.before_state), id=item.id)
                and item.operation == "permission_apply"
            )
        if (
            verified
            and before is not None
            and current is not None
            and same_object(before, current)
            and pending.get("observed", current) == current
            and plan.get("owner")
            and target_owner(scope, path, config) == plan["owner"]
            and format_mode(current[2]) == plan.get("requested_mode")
            and plan.get("previous_mode") == format_mode(before[2])
            and plan.get("operation") == item.operation
        ):
            if reverse:
                await mark_restored(db, source_id, original.id, item.file_path)
            item.after_state = json.dumps(
                dict(
                    path=item.file_path,
                    identity=current,
                    previous_mode=plan["previous_mode"],
                    requested_mode=plan["requested_mode"],
                    resulting_mode=plan["requested_mode"],
                    target_kind=plan["target_kind"],
                    action="applied",
                    reason="recovered",
                    source_id=source_id,
                )
            )
            item.state = ItemState.COMPLETED
            job.completed_items = (job.completed_items or 0) + 1
        else:
            item.state = ItemState.FAILED
            item.error_message = (
                "Could not verify the interrupted permission change. Review the file."
            )
            job.failed_items = (job.failed_items or 0) + 1
        item.completed_at = datetime.now(UTC).isoformat()
    await db.flush()
