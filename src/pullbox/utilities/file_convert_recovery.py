"""Recover a File Converter rollback interrupted between filesystem and database commits."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from pullbox.core.exceptions import ValidationError
from pullbox.models import LibraryFile
from pullbox.services.archive_metadata_publication import _fingerprint
from pullbox.services.deletion_recovery import ephemeral
from pullbox.services.library_conversion_files import (
    ConversionFile,
    ConversionPlan,
    check_directories,
    decode_plan,
    matches,
)
from pullbox.utilities.executors import rollback_files
from pullbox.utilities.executors.rollback_files import Restore, _moved, _verify
from pullbox.utilities.file_convert_receipts import NO_RECEIPT, original
from pullbox.utilities.logging_config import persist_runtime_utility_log
from pullbox.utilities.models import ItemState, JobType, UtilityJob, UtilityJobItem

if TYPE_CHECKING:
    from pathlib import Path

logger = structlog.get_logger(__name__)


def held_path(output: Path, child_id: str) -> Path:
    return output.with_name(".pullbox-rollback-" + UUID(child_id).hex)


async def checkpoint(
    db: AsyncSession, child_id: str, ref: dict[str, Any], staged: ConversionFile
) -> None:
    """Persist evidence before hiding the CBZ. Trash stays intact until commit."""
    engine = db.bind
    if not isinstance(engine, AsyncEngine):
        raise ValidationError(NO_RECEIPT)
    if ephemeral(engine):
        return
    data = {**ref, "publishing": staged.model_dump(mode="json")}
    async with AsyncSession(engine) as journal, journal.begin():
        if not await journal.scalar(
            update(UtilityJobItem)
            .where(
                UtilityJobItem.id == child_id,
                UtilityJobItem.state == ItemState.IN_PROGRESS,
                UtilityJobItem.operation == "rollback_convert",
            )
            .values(before_state=json.dumps(data))
            .returning(UtilityJobItem.id)
        ):
            raise ValidationError(NO_RECEIPT)


def _inspect(
    plan: ConversionPlan, staged: ConversionFile, held: Path
) -> tuple[Restore, ConversionFile | None, ConversionFile | None]:
    check_directories(plan)
    path = plan.original.path
    if (
        staged.path.parent != path.parent
        or not staged.path.name.startswith(".pullbox-restore-")
        or staged.digest != plan.original.digest
        or staged.path in plan.paths
    ):
        raise ValidationError(NO_RECEIPT)
    backup = _verify(plan.backup.path, plan.original.digest, plan.backup)
    moved = _fingerprint(held) is not None
    dest = held if moved else plan.output.path
    output = _verify(dest, plan.output.digest)
    if not matches(output.fingerprint, plan.output.fingerprint):
        raise ValidationError(NO_RECEIPT)
    published = (moved or not plan.same_path) and _fingerprint(path) is not None
    candidate = None
    if published:
        if not moved or _fingerprint(staged.path) is not None:
            raise ValidationError(NO_RECEIPT)
        candidate = _verify(path, staged.digest)
        if not matches(candidate.fingerprint, staged.fingerprint):
            raise ValidationError(NO_RECEIPT)
    elif _fingerprint(staged.path) is not None:
        candidate = _verify(staged.path, staged.digest, staged)
    restore = Restore(original=path, backup=backup, output=plan.output, pages=None)
    return restore, output if moved else None, candidate


async def _compensate(
    db: AsyncSession,
    job: UtilityJob,
    item: UtilityJobItem,
    ref: dict[str, Any],
    staged: ConversionFile,
) -> None:
    from pullbox.utilities.executors.rollback_registration import guard_conversion

    if not job.parent_job_id:
        raise ValidationError(NO_RECEIPT)
    source = await original(db, item, job.parent_job_id, ref)
    after = json.loads(source.after_state or "{}")
    plan = decode_plan(after["conversion_plan"])
    held = held_path(plan.output.path, item.id)
    restore, parked, candidate = await asyncio.to_thread(_inspect, plan, staged, held)
    await guard_conversion(db, restore, json.loads(source.before_state or "{}"), after)
    check_directories(plan)
    if _fingerprint(restore.backup.path) != restore.backup.fingerprint:
        raise ValidationError(NO_RECEIPT)
    if parked:
        if plan.output.path != plan.original.path and _fingerprint(plan.output.path) is not None:
            raise ValidationError(NO_RECEIPT)
        if candidate and candidate.path == plan.original.path:
            candidate = _moved(candidate, staged.path)
        _moved(parked, plan.output.path)
    if candidate:
        rollback_files._remove_unchanged(candidate)
    item.before_state = json.dumps(ref)


async def _finish_cleanup(
    db: AsyncSession, parent_id: str, item: UtilityJobItem, ref: dict[str, Any]
) -> bool:
    """A hard stop can follow the database commit but precede the cleanup callback."""
    from pullbox.utilities.executors.rollback_registration import (
        check_root,
        guard_paths,
        registration,
    )

    if ref.pop("restored_by", None) != item.id:
        return False
    saved = json.loads(item.after_state or "{}")
    restore = Restore.model_validate(saved["restore"])
    if not restore.output:
        raise ValidationError(NO_RECEIPT)
    held = held_path(restore.output.path, item.id)
    if _fingerprint(held) is None and _fingerprint(restore.backup.path) is None:
        return False
    source = await original(db, item, parent_id, ref, committed=True)
    plan = decode_plan(json.loads(source.after_state or "{}")["conversion_plan"])
    restored = ConversionFile.model_validate(saved["restored"])
    if (
        plan.original.path != restore.original
        or plan.output.path != restore.output.path
        or plan.backup.path != restore.backup.path
    ):
        raise ValidationError(NO_RECEIPT)

    def inspect() -> list[ConversionFile]:
        check_directories(plan)
        actual = _verify(restore.original, plan.original.digest, restored)
        if actual != restored:
            raise ValidationError(NO_RECEIPT)
        leftovers = []
        for path, proof in ((held, plan.output), (plan.backup.path, plan.backup)):
            if _fingerprint(path) is not None:
                found = _verify(path, proof.digest)
                if not matches(found.fingerprint, proof.fingerprint):
                    raise ValidationError(NO_RECEIPT)
                leftovers.append(found)
        return leftovers

    leftovers = await asyncio.to_thread(inspect)
    fid = plan.binding.file_id
    await guard_paths(db, restore, registered_id=fid)
    await check_root(db, plan.binding.root_id, restore.original)
    if fid is not None:
        file = await db.get(LibraryFile, fid, with_for_update=True, populate_existing=True)
        if not file or registration(file) != saved.get("registration"):
            raise ValidationError(NO_RECEIPT)
    check_directories(plan)
    if any(_fingerprint(f.path) != f.fingerprint for f in [restored, *leftovers]):
        raise ValidationError(NO_RECEIPT)
    for artifact in leftovers:
        rollback_files._remove_unchanged(artifact)
    return True


async def recover_rollback(db: AsyncSession, job: UtilityJob) -> None:
    """Restore the last committed state before normal pause or cancellation handling."""
    parent = await db.get(UtilityJob, job.parent_job_id) if job.parent_job_id else None
    if not parent or parent.job_type != JobType.FILE_CONVERT:
        return
    rows = await db.scalars(
        select(UtilityJobItem).where(
            UtilityJobItem.job_id == job.id,
            UtilityJobItem.state.in_([ItemState.IN_PROGRESS, ItemState.COMPLETED]),
            UtilityJobItem.operation == "rollback_convert",
        )
    )
    for item in rows:
        committed = item.state == ItemState.COMPLETED
        message = "Verified the converted file after interrupted rollback."
        level = "INFO"
        try:
            ref = json.loads(item.before_state or "{}")
            if not isinstance(ref, dict):
                raise ValidationError(NO_RECEIPT)
            if committed:
                if not await _finish_cleanup(db, parent.id, item, ref):
                    continue
                message = "Verified the restored file and completed interrupted rollback cleanup."
            elif "publishing" not in ref:
                continue
            else:
                staged = ConversionFile.model_validate(ref.pop("publishing"))
                await _compensate(db, job, item, ref, staged)
        except (OSError, ValueError, TypeError, KeyError, ValidationError):
            logger.warning("converter_rollback_needs_review", job_id=job.id, item_id=item.id)
            if committed:
                message = (
                    "Rollback saved. Review the restored file, temporary CBZ and Trash "
                    "before cleanup."
                )
                level = "WARNING"
                item.warning_message = message
                job.warning_count = (job.warning_count or 0) + 1
            else:
                message = (
                    "Could not verify interrupted rollback. Review the original, CBZ and Trash "
                    "before retrying. No conversion was replayed."
                )
                level = "ERROR"
                item.state = ItemState.FAILED
                item.completed_at = datetime.now(UTC).isoformat()
                item.error_message = message
                job.failed_items = (job.failed_items or 0) + 1
        persist_runtime_utility_log(
            db,
            configured_level="INFO",
            job_id=job.id,
            item_id=item.id,
            file_path=item.file_path,
            level=level,
            message=message,
            extra={"recovered": level == "INFO"},
        )
    await db.flush()
