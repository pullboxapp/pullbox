"""Server-side evidence for Integrity Check restart and per-file rollback."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from pullbox.core.exceptions import ValidationError
from pullbox.services.db_check_continuity import fingerprint
from pullbox.utilities.base_executor import ItemResult
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models import Issue, LibraryFile
    from pullbox.utilities.base_executor import ProcessedItem

NO_RECEIPT = "No complete Integrity Check recovery record. Review the file and Trash."
_ACTIONS = ("integrity_report", "integrity_quarantine")
_SAVED = (ItemState.COMPLETED, ItemState.FAILED)


def report_stamp(issue: Issue) -> str:
    return fingerprint(
        (issue.integrity_checked_at, issue.integrity_status, issue.integrity_details)
    )


def scan_stamp(file: LibraryFile, issue: Issue | None, expected: str | None) -> str:
    from pullbox.utilities.executors.rollback_registration import registration

    return fingerprint((registration(file), expected, report_stamp(issue) if issue else None))


def _proof(item: UtilityJobItem, before: dict[str, Any], after: dict[str, Any]) -> str:
    return fingerprint((item.job_id, item.id, item.file_path, item.operation, before, after))


def record(
    item: UtilityJobItem, issue: Issue, before: dict[str, Any], after: dict[str, Any]
) -> None:
    # A failed inspection can still save a report; an untracked scan changes nothing.
    item.operation = "integrity_" + after["action"]
    before["saved_report"] = report_stamp(issue)
    before["integrity_receipt"] = _proof(item, before, after)
    item.before_state = json.dumps(before)
    item.after_state = json.dumps(after)


async def recoverable_integrity(db: AsyncSession, ids: list[str]) -> set[str]:
    if not ids:
        return set()
    item = UtilityJobItem
    return set(
        await db.scalars(
            select(item.job_id)
            .distinct()
            .where(
                item.job_id.in_(ids),
                item.operation.in_(_ACTIONS),
                item.state.in_(_SAVED),
                item.before_state.not_in(["", "{}"]),
                item.after_state.not_in(["", "{}"]),
            )
        )
    )


def _record(item: UtilityJobItem) -> dict[str, Any]:
    try:
        before = json.loads(item.before_state or "{}")
        after = json.loads(item.after_state or "{}")
        proof = before.pop("integrity_receipt")
        if (
            item.operation in _ACTIONS
            and item.operation == "integrity_" + after["action"]
            and before["path"] == item.file_path
            and proof == _proof(item, before, after)
        ):
            return {"before_state": before, "after_state": after, "proof": proof}
    except (AttributeError, KeyError, TypeError, ValueError):
        pass
    raise ValidationError(NO_RECEIPT)


async def rollback_context(db: AsyncSession, parent: UtilityJob) -> dict[str, Any]:
    if parent.state not in (JobState.COMPLETED, JobState.CANCELLED):
        raise ValidationError(NO_RECEIPT)
    rows = await db.scalars(
        select(UtilityJobItem)
        .where(
            UtilityJobItem.job_id == parent.id,
            UtilityJobItem.state.in_(_SAVED),
            UtilityJobItem.operation.in_(_ACTIONS),
        )
        .order_by(UtilityJobItem.item_index.desc())
    )
    items = []
    records = {}
    for row in rows:
        records[row.id] = _record(row)
        items.append(
            {
                "integrity_item": row.id,
                "file_path": row.file_path,
                "operation": "rollback_" + row.operation,
                "proof": records[row.id]["proof"],
            }
        )
    return {
        "parent_job_type": parent.job_type,
        "parent_job_id": parent.id,
        "items": items,
        "rollback_context": {"defer_restore": True, "records": records},
    }


def prepare(item: dict[str, Any], context: dict[str, Any]) -> ProcessedItem:
    """Never take original metadata, paths or a requested action from a queued child."""
    from pullbox.utilities.base_executor import ProcessedItem
    from pullbox.utilities.executors.integrity_checker import IntegrityCheckerExecutor
    from pullbox.utilities.executors.integrity_recovery import interrupted_publication

    source = item.get("integrity_item")
    saved = context["records"].get(source)
    if not saved or saved["proof"] != item.get("proof"):
        return ProcessedItem(item["id"], ItemResult.FAILED, error_message=NO_RECEIPT)
    result = interrupted_publication(item, saved)
    if result is None:
        result = IntegrityCheckerExecutor().rollback_item({"id": item["id"], **saved}, {}, context)
    result.before_state = {"integrity_item": source, "proof": saved["proof"]}
    return result


async def undo(
    db: AsyncSession,
    child: UtilityJobItem,
    data: dict[str, Any],
    result: ProcessedItem,
    parent_id: str,
) -> None:
    from pullbox.utilities.executors.integrity_recovery import restore_integrity

    if result.result != ItemResult.COMPLETED:
        return
    # SQLite needs the queue changes unflushed until the publication checkpoint commits.
    with db.no_autoflush:
        job = await db.get(UtilityJob, child.job_id)
        source = await db.get(UtilityJobItem, data["integrity_item"], with_for_update=True)
    if (
        not job
        or job.job_type != JobType.ROLLBACK
        or job.parent_job_id != parent_id
        or not source
        or source.job_id != parent_id
        or source.state not in _SAVED
        or child.file_path != source.file_path
        or child.operation != "rollback_" + source.operation
    ):
        raise ValidationError(NO_RECEIPT)
    saved = _record(source)
    if saved["proof"] != data["proof"]:
        raise ValidationError(NO_RECEIPT)
    await restore_integrity(db, saved, result, queued=data)
    source.state = ItemState.ROLLED_BACK


async def verify_completion(db: AsyncSession, job: UtilityJob) -> None:
    """A crash after the final file commit can leave an empty pending list."""
    if not job.total_items or job.total_items != job.completed_items:
        raise ValidationError(NO_RECEIPT)
    children = await db.scalars(select(UtilityJobItem).where(UtilityJobItem.job_id == job.id))
    pending = {}
    for child in children:
        data = json.loads(child.before_state or "{}")
        if child.state != ItemState.COMPLETED or not data.get("integrity_item"):
            raise ValidationError(NO_RECEIPT)
        pending[data["integrity_item"]] = (data.get("proof"), child.file_path)
    if len(pending) != job.total_items:
        raise ValidationError(NO_RECEIPT)
    originals = await db.stream_scalars(
        select(UtilityJobItem)
        .where(
            UtilityJobItem.job_id == job.parent_job_id,
            UtilityJobItem.operation.in_(_ACTIONS),
        )
        .execution_options(yield_per=32)
    )
    async for row in originals:
        if row.state != ItemState.ROLLED_BACK:
            raise ValidationError(NO_RECEIPT)
        if row.id in pending and pending.pop(row.id) != (_record(row)["proof"], row.file_path):
            raise ValidationError(NO_RECEIPT)
    if pending:
        raise ValidationError(NO_RECEIPT)
