"""Coordinated conversion and optional XML synchronization for both converter utilities."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import func, select

from pullbox.core.exceptions import JobCancelledError, ValidationError
from pullbox.core.file_safety import get_archive_size_limit_bytes
from pullbox.models import LibraryFile
from pullbox.models.library import LibraryFileStorageMode
from pullbox.models.library_conversion import LibraryConversion
from pullbox.services.archive_metadata_binding import (
    ArchiveMetadataBindingError,
    require_unowned_metadata_file,
)
from pullbox.services.archive_metadata_publication import _file_work
from pullbox.services.archive_metadata_rendering import ArchiveMetadataRenderError
from pullbox.services.issue_file_metadata import file_metadata_error, prepare_file_metadata
from pullbox.services.library_conversion_files import (
    ConversionSelection,
    decode_plan,
    inspect_conversion,
    matches,
    require_writable_conversion_source,
    verify_conversion_source,
)
from pullbox.services.library_conversion_recovery import read_conversion_binding, recover_conversion
from pullbox.services.library_convert_service import convert_library_file
from pullbox.services.metadata_sync import pair_review_reason
from pullbox.services.metadata_sync_exemption import approval_matches
from pullbox.services.metadata_sync_size import measure_size_review
from pullbox.utilities.base_executor import ItemResult, ProcessedItem
from pullbox.utilities.executors.archive_metadata_staging import ArchiveMetadataStagingError
from pullbox.utilities.executors.rollback_registration import registration
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation
from pullbox.utilities.logging_config import persist_runtime_utility_log
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem

logger = structlog.get_logger(__name__)


def paired_mass_enabled(config: dict[str, Any]) -> bool:
    return 2 in config.get("steps", [])


async def completed_receipt(factory: Any, item_id: str) -> ProcessedItem | None:
    async with factory() as session:
        row = await session.scalar(
            select(LibraryConversion).where(LibraryConversion.operation_id == str(UUID(item_id)))
        )
        if row is None:
            return None
        encoded = row.plan_json
        state = await recover_conversion(session, UUID(item_id))
        if state != "complete":
            raise ValidationError("Conversion recovery needs review; the original was preserved.")
        plan = decode_plan(encoded)
        actual = await inspect_conversion(plan)
        unchanged = plan.same_path or actual["original"] is None
        for name in ("output", "backup"):
            artifact = actual[name]
            unchanged = unchanged and bool(
                artifact is not None
                and matches(artifact.fingerprint, getattr(plan, name).fingerprint)
                and artifact.digest == getattr(plan, name).digest
            )
        if not unchanged:
            raise ValidationError(
                "Converted files changed; review them before retrying or rollback."
            )
        binding = await read_conversion_binding(session, plan.output.path)
        if (binding.file_id, binding.issue_id, binding.root_id) != (
            plan.binding.file_id,
            plan.binding.issue_id,
            plan.binding.root_id,
        ):
            raise ValidationError("The converted file's library match changed; review it first.")
        owner = (
            await session.get(LibraryFile, binding.file_id) if binding.file_id is not None else None
        )
        paired = plan.metadata_state_digest is not None
        if (paired or binding.file_id is not None) and (
            not owner or owner.file_hash != plan.output.digest
        ):
            raise ValidationError("The converted file checksum needs review.")
        item = await session.get(UtilityJobItem, item_id)
        before = json.loads(item.before_state or "{}") if item else {}
        before.update(path=str(plan.original.path), format=plan.original.path.suffix.lstrip("."))
        inheritance = {}
        if owner and plan.projection and "initial_projection" in before:
            # Recovery may run long after publication. Never adopt a later edit as our own.
            current = (owner.naming_snapshot or {}).get("initial_projection")
            projected = plan.projection.model_dump(mode="json")
            if any(projected.values()):
                if (
                    not isinstance(current, dict)
                    or current.get("output_digest") != plan.output.digest
                    or current.get("path") != str(plan.output.path)
                    or current.get("file_id") != owner.id
                    or any(current.get(key) != value for key, value in projected.items())
                ):
                    raise ValidationError(
                        "The converted file's inheritance changed. Review both copies."
                    )
            elif current is not None:
                raise ValidationError(
                    "The converted file's inheritance changed. Review both copies."
                )
            inheritance["initial_projection"] = current
        return ProcessedItem(
            item_id,
            ItemResult.COMPLETED,
            before_state=before,
            after_state={
                "path": str(plan.output.path),
                "format": "cbz",
                "original_path": str(plan.backup.path),
                "metadata_embedded": paired,
                "verified": True,
                "size_exemption_used": plan.used_sync_exemption,
                "issue_id": binding.issue_id,
                "conversion_plan": encoded,
                "registration": registration(owner) if owner else None,
                **inheritance,
            },
            log_entries=[
                (
                    "INFO",
                    (
                        "Converted with reconciled ComicInfo.xml and MetronInfo.xml; "
                        "original backed up."
                        if paired
                        else "Converted and verified without editing metadata; original backed up."
                    )
                    + (" Used the saved file size approval." if plan.used_sync_exemption else ""),
                    {"issue_id": binding.issue_id, "size_exemption_used": plan.used_sync_exemption},
                )
            ],
        )


async def process_paired_mass(
    item_data: dict[str, Any], config: dict[str, Any], context: dict[str, Any]
) -> ProcessedItem:
    from pullbox.utilities.executors.mass_convert_pipeline import _resolve_effective_trash_directory

    item_id = item_data["id"]
    source = Path(item_data["file_path"])
    factory = context["factory"]
    selection = (
        ConversionSelection.model_validate(item_data["selection"])
        if "selection" in item_data
        else None
    )
    paired = paired_mass_enabled(config)
    task: asyncio.Task[ProcessedItem | None] | None = None

    def skipped(reason: str) -> ProcessedItem:
        return ProcessedItem(
            item_id,
            ItemResult.SKIPPED,
            warning_message=reason,
            before_state={"path": str(source)},
            after_state={"path": str(source), "reason": reason},
            log_entries=[("WARNING", reason, {})],
        )

    def review(
        reason: str, *, fields: list[str] | None = None, outcome: str = "metadata_review"
    ) -> ProcessedItem:
        result = skipped(reason)
        detail = {"outcome": outcome, "issue_id": issue_id, "fields": fields or []}
        result.after_state.update(detail)
        result.log_entries = [("WARNING", f"{source.name}: {reason}", detail)]
        return result

    def size_review() -> ProcessedItem:
        return review(
            f"The expanded comic exceeds the {limit // 1048576} MiB limit. "
            "Review the archive size before retrying. The original was not changed.",
            outcome="size_review",
        )

    async def check_control(job_id: str) -> None:
        async with factory() as session:
            job = await session.get(UtilityJob, job_id)
            if job is None or job.state not in {JobState.RUNNING, JobState.PAUSING}:
                raise JobCancelledError("Conversion cancelled; private preparation stopped.")
            await ensure_no_active_import_file_mutation(session)

    try:
        receipt = await completed_receipt(factory, item_id)
        if receipt is not None:
            return receipt
        if source.suffix.casefold() == ".cbz" and config.get("repack_cbz") is not True:
            return skipped("Repacking existing CBZ files was not selected.")
        if not paired and not selection:
            raise ValidationError("Metadata synchronization was not requested.")
        if source.suffix.casefold() not in {".cbz", ".cb7", ".cbr", ".pdf"}:
            return skipped(
                "Paired Mass Convert supports managed CBZ, CBR, CB7, and PDF files only."
            )
        async with factory.begin() as session:
            item = await session.get(UtilityJobItem, item_id)
            if item is None:
                raise ValidationError("Conversion job item is no longer available.")
            job_id = item.job_id
            file = await session.scalar(
                select(LibraryFile).where(LibraryFile.file_path == str(source))
            )
            if paired and (file is None or file.issue_id is None):
                return skipped(
                    "A verified library issue match is required; the file was left unchanged."
                )
            if file and file.storage_mode is not LibraryFileStorageMode.MANAGED:
                return skipped(
                    "Referenced files cannot be converted; the source was left unchanged."
                )
            issue_id = file.issue_id if file else None
            file_id = file.id if file else None
            limit = await get_archive_size_limit_bytes(session)
            if file:
                await require_unowned_metadata_file(session, file.id)
            try:
                binding = await read_conversion_binding(session, source)
            except ValidationError:
                return skipped(
                    "This library root does not allow managed conversion; "
                    "the source was left unchanged."
                )
            try:
                if selection:
                    selection.check(source, binding)
                else:
                    require_writable_conversion_source(source)
            except ValidationError as exc:
                return skipped(str(exc))
            before = json.loads(item.before_state or "{}")
            before.update(
                {
                    "path": str(source),
                    "format": source.suffix.lstrip("."),
                    "has_comicinfo": file.has_comicinfo if file else None,
                    "issue_id": issue_id,
                    "initial_projection": (file.naming_snapshot or {}).get("initial_projection")
                    if file
                    else None,
                }
            )
            item.before_state = json.dumps(before)
        await check_control(job_id)

        async def convert() -> ProcessedItem | None:
            if not paired:
                async with factory() as session:
                    await convert_library_file(
                        session,
                        source=source,
                        selection=selection,
                        trash_dir=_resolve_effective_trash_directory(config.get("trash_folder")),
                        trash_relative_path=item_data.get("trash_relative_path") or source.name,
                        operation_id=UUID(item_id),
                        repack_cbz=config.get("repack_cbz") is True,
                        pdf_quality=config.get("pdf_quality", "medium"),
                    )
                return None
            assert file is not None and issue_id is not None and file_id is not None
            async with factory() as reader:
                try:
                    prepared = await prepare_file_metadata(
                        reader,
                        issue_id,
                        expected_file_id=file_id,
                        check_catalog_count=True,
                        automatic_pair=True,
                    )
                except ArchiveMetadataBindingError as exc:
                    if exc.code == "source_changed" and binding.expected_digest:
                        # Stat drift may preempt the converter's normal input checksum check.
                        await _file_work(
                            lambda stop: verify_conversion_source(
                                source, binding.expected_digest, stop
                            )
                        )
                    if exc.code not in {
                        "identity_requires_review",
                        "metadata_requires_review",
                        "parent_identity_missing",
                        "partial_issue",
                    }:
                        raise ValidationError(file_metadata_error(exc)) from exc
                    return review(file_metadata_error(exc))
                except ArchiveMetadataRenderError as exc:
                    if exc.code == "archive_decompressed_size":
                        return size_review()
                    if exc.code in {
                        "archive_unreadable",
                        "unsafe_comicinfo_archive",
                        "approval_changed",
                        "file_changed",
                    }:
                        raise ValidationError(file_metadata_error(exc)) from exc
                    return review(file_metadata_error(exc))
            preview = prepared.preview
            if preview.file_id != file_id or prepared.target.path != source:
                raise ValidationError("The issue file changed. Refresh the conversion preview.")
            fields = [
                "Summary" if conflict.key == "issue.description" else conflict.label
                for conflict in preview.conflicts
            ]
            if source.suffix.casefold() == ".cbz" and not approval_matches(
                file, prepared.target.binding, file.file_hash, limit
            ):
                size = await asyncio.to_thread(
                    measure_size_review, prepared.target, preview.review_key, limit
                )
                if size:
                    return review(
                        f"Expanded size exceeds the {limit // 1048576} MiB limit. "
                        "Review the size in Rescan or metadata synchronization, save a "
                        "file-specific approval, then refresh the conversion preview.",
                        fields=fields,
                        outcome="size_review",
                    )
            if (
                preview.publisher_id_removal
                or preview.rating_confirmation
                or preview.credit_removals
            ):
                return review(
                    "Confirm the proposed changes in Edit metadata before converting.",
                    fields=fields,
                )
            if not (preview.ready and preview.unchanged and not preview.conflicts) and (
                reason := pair_review_reason(prepared, allow_conversion=True)
            ):
                return review(reason, fields=fields)
            await check_control(job_id)
            async with factory() as session:
                await convert_library_file(
                    session,
                    source=source,
                    trash_dir=_resolve_effective_trash_directory(config.get("trash_folder")),
                    trash_relative_path=item_data.get("trash_relative_path") or source.name,
                    operation_id=UUID(item_id),
                    require_paired_metadata=True,
                    reviewed_metadata=prepared,
                    file_sync=True,
                    selection=selection,
                    pdf_quality=config.get("pdf_quality", "medium"),
                    repack_cbz=config.get("repack_cbz") is True,
                )
            return None

        task = asyncio.create_task(convert())
        while not task.done():
            done, _ = await asyncio.wait({task}, timeout=0.2)
            if not done:
                await check_control(job_id)
        if held := await task:
            return held
        receipt = await completed_receipt(factory, item_id)
        if receipt is None:
            raise ValidationError(
                "Conversion completed without its durable receipt; review the file."
            )
        return receipt
    except (JobCancelledError, asyncio.CancelledError):
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
        # A short publication may already have committed. Keep its rollback receipt.
        try:
            receipt = await completed_receipt(factory, item_id)
            if receipt is not None:
                return receipt
        except ValidationError:
            pass
        return ProcessedItem(item_id, ItemResult.CANCELLED)
    except ArchiveMetadataBindingError as exc:
        if exc.code == "import_operation_active":
            return skipped(
                "An unfinished import or rollback controls this file. "
                "Finish or cancel it, then retry."
            )
        return ProcessedItem(
            item_id,
            ItemResult.FAILED,
            error_message="Review the file's issue identity before converting.",
        )
    except Exception as exc:
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
        with suppress(ValidationError):
            receipt = await completed_receipt(factory, item_id)
            if receipt is not None:
                return receipt
        if isinstance(exc.__cause__, ArchiveMetadataStagingError):
            if exc.__cause__.code == "archive_decompressed_size":
                return size_review()
            if exc.__cause__.code == "metadata_conflict":
                return review("Review the file in Edit metadata before converting.")
        return ProcessedItem(item_id, ItemResult.FAILED, error_message=str(exc))


async def recover_conversion_jobs(factory: Any) -> None:
    """Settle interrupted converter items carrying an existing conversion receipt."""
    from pullbox.services.utility_operation_progress import project_utility_operation_progress

    cursor = 0
    while True:
        async with factory() as session:
            rows = (
                await session.execute(
                    select(LibraryConversion.id, UtilityJobItem.id)
                    .join(
                        UtilityJobItem,
                        func.replace(LibraryConversion.operation_id, "-", "") == UtilityJobItem.id,
                    )
                    .join(UtilityJob, UtilityJob.id == UtilityJobItem.job_id)
                    .where(
                        LibraryConversion.id > cursor,
                        UtilityJob.job_type.in_(
                            [JobType.MASS_CONVERT_PIPELINE, JobType.FILE_CONVERT]
                        ),
                        UtilityJobItem.state.in_([ItemState.IN_PROGRESS, ItemState.PENDING]),
                        UtilityJob.state.in_(
                            [
                                JobState.RUNNING,
                                JobState.PAUSING,
                                JobState.CANCELLING,
                                JobState.PAUSED,
                            ]
                        ),
                    )
                    .order_by(LibraryConversion.id)
                    .limit(64)
                )
            ).all()
        if not rows:
            return
        for row_id, item_id in rows:
            cursor = row_id
            try:
                receipt = await completed_receipt(factory, item_id)
                if receipt is None:
                    continue
            except (ValidationError, OSError, ValueError):
                logger.warning("conversion_receipt_needs_review", item_id=item_id)
                receipt = None
            async with factory.begin() as session:
                item = await session.get(UtilityJobItem, item_id)
                if item is None or item.state not in {ItemState.PENDING, ItemState.IN_PROGRESS}:
                    continue
                job = await session.get(UtilityJob, item.job_id)
                if job is None:
                    continue
                if receipt is None:
                    # An existing journal is never permission to replay a conversion.
                    item.state = ItemState.FAILED
                    item.error_message = (
                        "Conversion recovery could not verify the files. Review the source, "
                        "CBZ and Trash before retrying. No conversion was replayed."
                    )
                else:
                    item.state = ItemState.COMPLETED
                    receipt.after_state["recovered"] = True
                    item.before_state = json.dumps(receipt.before_state)
                    item.after_state = json.dumps(receipt.after_state)
                    item.error_message = None
                item.completed_at = datetime.now(UTC).isoformat()
                persist_runtime_utility_log(
                    session,
                    configured_level="INFO",
                    job_id=job.id,
                    item_id=item.id,
                    file_path=item.file_path,
                    level="ERROR" if item.error_message else "INFO",
                    message=item.error_message
                    or "Verified conversion and restored rollback details after restart.",
                    extra={"recovered": receipt is not None},
                )
                await session.flush()
                counts = dict(
                    (
                        await session.execute(
                            select(UtilityJobItem.state, func.count())
                            .where(UtilityJobItem.job_id == job.id)
                            .group_by(UtilityJobItem.state)
                        )
                    )
                    .tuples()
                    .all()
                )
                job.completed_items = counts.get(ItemState.COMPLETED, 0)
                job.failed_items = counts.get(ItemState.FAILED, 0)
                job.skipped_items = counts.get(ItemState.SKIPPED, 0)
                settled = job.completed_items + job.failed_items + job.skipped_items
                if settled == job.total_items and job.state != JobState.CANCELLING:
                    if job.failed_items and not job.completed_items:
                        job.state = JobState.FAILED
                        tool = (
                            "File Converter"
                            if job.job_type == JobType.FILE_CONVERT
                            else "Mass Convert"
                        )
                        job.error_message = f"Check the {tool} exceptions before retrying."
                    else:
                        job.state = JobState.COMPLETED
                    job.completed_at = item.completed_at
                await project_utility_operation_progress(session, job)
