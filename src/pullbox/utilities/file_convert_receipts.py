"""Bind each File Converter undo to its original, independently committed receipt."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import func, select

from pullbox.core.exceptions import ValidationError
from pullbox.models.library_conversion import LibraryConversion
from pullbox.services.db_check_continuity import fingerprint
from pullbox.utilities.base_executor import ItemResult, ProcessedItem
from pullbox.utilities.executors.rollback_files import restore_item
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.utilities.base_executor import ApplyResult

NO_RECEIPT = "No verified File Converter rollback record. Review the file and Trash."


async def recoverable(db: AsyncSession, ids: list[str]) -> set[str]:
    if not ids:
        return set()
    return set(
        await db.scalars(
            select(UtilityJobItem.job_id)
            .join(
                LibraryConversion,
                func.replace(LibraryConversion.operation_id, "-", "") == UtilityJobItem.id,
            )
            .distinct()
            .where(
                LibraryConversion.active.is_(False),
                LibraryConversion.state == "complete",
                UtilityJobItem.job_id.in_(ids),
                UtilityJobItem.operation == "convert",
                UtilityJobItem.state == ItemState.COMPLETED,
                UtilityJobItem.after_state.contains('"conversion_plan"'),
            )
        )
    )


def reference(row: UtilityJobItem) -> dict[str, Any]:
    return {
        "conversion_item": row.id,
        "file_path": row.file_path,
        "operation": "rollback_convert",
        "proof": fingerprint(
            (row.job_id, row.id, row.file_path, row.operation, row.before_state, row.after_state)
        ),
    }


async def rollback_context(db: AsyncSession, parent: UtilityJob) -> dict[str, Any]:
    if parent.state not in (JobState.COMPLETED, JobState.CANCELLED):
        raise ValidationError(NO_RECEIPT)
    rows = await db.scalars(
        select(UtilityJobItem)
        .where(UtilityJobItem.job_id == parent.id, UtilityJobItem.state == ItemState.COMPLETED)
        .order_by(UtilityJobItem.item_index.desc())
    )
    records = {row.id: row for row in rows}
    return {
        "parent_job_type": parent.job_type,
        "parent_job_id": parent.id,
        "items": [reference(row) for row in records.values()],
        "rollback_context": {"defer_restore": True, "conversions": records},
    }


def prepare(data: dict[str, Any], context: dict[str, Any]) -> ProcessedItem:
    row = context["conversions"].get(data.get("conversion_item"))
    if not row or data != {"id": data["id"], **reference(row)} or row.operation != "convert":
        return ProcessedItem(data["id"], ItemResult.FAILED, error_message=NO_RECEIPT)
    result = restore_item(
        {"id": data["id"], "before_state": row.before_state, "after_state": row.after_state},
        context,
    )
    result.before_state = reference(row)
    return result


async def original(
    db: AsyncSession,
    child: UtilityJobItem,
    parent_id: str,
    ref: dict[str, Any],
    *,
    committed: bool = False,
) -> UtilityJobItem:
    row = await db.get(UtilityJobItem, ref.get("conversion_item"), with_for_update=True)
    if (
        not row
        or row.job_id != parent_id
        or row.state != (ItemState.ROLLED_BACK if committed else ItemState.COMPLETED)
        or row.operation != "convert"
        or child.operation != "rollback_convert"
        or row.file_path != child.file_path
        or ref != reference(row)
    ):
        raise ValidationError(NO_RECEIPT)
    journal = await db.scalar(
        select(LibraryConversion).where(LibraryConversion.operation_id == str(UUID(row.id)))
    )
    after = json.loads(row.after_state or "{}")
    if (
        not journal
        or journal.active
        or journal.state != "complete"
        or journal.plan_json != after.get("conversion_plan")
    ):
        raise ValidationError(NO_RECEIPT)
    return row


async def undo(
    db: AsyncSession,
    child: UtilityJobItem,
    data: dict[str, Any],
    result: ProcessedItem,
    parent_id: str,
) -> ApplyResult:
    from pullbox.utilities.base_executor import ApplyResult
    from pullbox.utilities.executors.rollback_registration import restore_conversion

    if result.result != ItemResult.COMPLETED:
        return ApplyResult()
    with db.no_autoflush:
        job = await db.get(UtilityJob, child.job_id)
        if (
            not job
            or job.job_type != JobType.ROLLBACK
            or job.parent_job_id != parent_id
            or data["id"] != child.id
        ):
            raise ValidationError(NO_RECEIPT)
        row = await original(db, child, parent_id, result.before_state)
        applied = await restore_conversion(
            db,
            {"before_state": row.before_state, "after_state": row.after_state},
            result,
            checkpoint_id=child.id,
        )
    row.state = ItemState.ROLLED_BACK
    # Replace the independently committed publication checkpoint with a receipt
    # distinct from the initial payload, even if the ORM has cached that payload.
    child.before_state = json.dumps({**result.before_state, "restored_by": child.id})
    child.after_state = json.dumps(result.after_state)
    return applied


async def verify_completion(db: AsyncSession, job: UtilityJob) -> None:
    # The last item may already have committed before a restart. Do not infer
    # success from an empty pending list, or count a prior partial undo twice.
    if not job.total_items or job.completed_items != job.total_items:
        raise ValidationError(NO_RECEIPT)
    children = await db.scalars(select(UtilityJobItem).where(UtilityJobItem.job_id == job.id))
    proofs = {}
    for child in children:
        ref = json.loads(child.before_state or "{}")
        if (
            child.state != ItemState.COMPLETED
            or ref.pop("restored_by", None) != child.id
            or ref.get("file_path") != child.file_path
        ):
            raise ValidationError(NO_RECEIPT)
        proofs[ref.get("conversion_item")] = ref
    if len(proofs) != job.total_items:
        raise ValidationError(NO_RECEIPT)
    rows = await db.scalars(
        select(UtilityJobItem).where(
            UtilityJobItem.job_id == job.parent_job_id,
            UtilityJobItem.state.in_((ItemState.COMPLETED, ItemState.ROLLED_BACK)),
        )
    )
    for row in rows:
        if row.state != ItemState.ROLLED_BACK or (
            row.id in proofs and proofs.pop(row.id) != reference(row)
        ):
            raise ValidationError(NO_RECEIPT)
    if proofs:
        raise ValidationError(NO_RECEIPT)
