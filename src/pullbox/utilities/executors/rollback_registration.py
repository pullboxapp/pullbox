"""Bind each restore to its original owner, not just the current occupant of a path."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from pullbox.core.exceptions import ValidationError
from pullbox.models import LibraryFile, LibraryRoot
from pullbox.models.library import LibraryFileStorageMode
from pullbox.services.archive_metadata_binding import require_unowned_metadata_file
from pullbox.services.file_variants import placement
from pullbox.services.library_conversion_files import ConversionFile
from pullbox.services.library_convert_service import _sync_converted_file_record
from pullbox.services.library_mutation_coordination import (
    lock_file_mutation_admission,
    require_no_archive_publication,
)
from pullbox.utilities.base_executor import ApplyResult, ItemResult, RuntimeLogEntry
from pullbox.utilities.executors.rollback_files import (
    Restore,
    _remove_unchanged,
    publish_restore,
    stage,
    state,
)
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.utilities.base_executor import ProcessedItem


def registration(file: LibraryFile) -> dict[str, Any]:
    return {
        "id": file.id,
        "root": file.library_root_id,
        "issue": file.issue_id,
        "storage": file.storage_mode.value,
        "path": file.file_path,
        "placement": placement(file),
        "checksum": file.file_hash,
    }


async def check_root(session: AsyncSession, root_id: int, path: Path) -> None:
    root = await session.get(LibraryRoot, root_id, with_for_update=True)
    if (
        not root
        or not root.enabled
        or not root.allow_managed_writes
        or not path.is_relative_to(Path(root.path).resolve())
    ):
        raise ValidationError("The library root no longer permits this restore.")


async def guard_paths(
    session: AsyncSession,
    restore: Restore,
    *,
    registered_id: int | None = None,
) -> None:
    await lock_file_mutation_admission(session)
    await ensure_no_active_import_file_mutation(session)
    paths = {restore.original, restore.backup.path}
    if restore.output:
        paths.add(restore.output.path)
    await require_no_archive_publication(session, *paths, include_descendants=False)
    blocked = select(LibraryFile.id).where(LibraryFile.file_path.in_([str(p) for p in paths]))
    if registered_id is not None:
        blocked = blocked.where(LibraryFile.id != registered_id)
    if await session.scalar(blocked):
        raise ValidationError("A rollback path now belongs to a library file. Review both copies.")


async def guard_conversion(
    session: AsyncSession, restore: Restore, before: dict[str, Any], after: dict[str, Any]
) -> LibraryFile | None:
    if restore.output is None:
        raise ValidationError("The converted file is missing from the rollback record.")
    owner = after.get("registration")
    file_id = owner["id"] if owner else None
    file = None
    await guard_paths(session, restore, registered_id=file_id)
    if file_id is not None:
        file = await session.get(LibraryFile, file_id, with_for_update=True, populate_existing=True)
        if (
            not file
            or file.storage_mode != LibraryFileStorageMode.MANAGED
            or file.file_path != str(restore.output.path)
            or file.file_hash != restore.output.digest
            or registration(file) != owner
        ):
            raise ValidationError("The converted file's library match changed. Review both copies.")
        await check_root(session, file.library_root_id, restore.original)
        await require_unowned_metadata_file(session, file_id)
        if "initial_projection" in after and (
            "initial_projection" not in before
            or (file.naming_snapshot or {}).get("initial_projection") != after["initial_projection"]
        ):
            raise ValidationError("The converted file's inheritance changed. Review both copies.")
    elif after.get("library_file_id") is not None:
        raise ValidationError("The original library registration cannot be verified.")
    elif "conversion_plan" in after:
        from pullbox.services.library_conversion_files import decode_plan

        binding = decode_plan(after["conversion_plan"]).binding
        if binding.file_id is not None:
            raise ValidationError("The original library registration cannot be verified.")
        await check_root(session, binding.root_id, restore.original)
    return file


async def restore_conversion(
    session: AsyncSession,
    item: dict[str, Any],
    processed: ProcessedItem,
    *,
    checkpoint_id: str | None = None,
) -> ApplyResult:
    if processed.result != ItemResult.COMPLETED or not processed.after_state.get("restore"):
        return ApplyResult()
    restore = Restore.model_validate(processed.after_state["restore"])
    if restore.output is None:
        raise ValidationError("The converted file is missing from the rollback record.")
    before, after = state(item, "before_state"), state(item, "after_state")
    immediate = processed.after_state.get("restored")
    staged = None
    held = None
    try:
        if not immediate:
            staged = await asyncio.to_thread(stage, restore, keep_backup=checkpoint_id is not None)
            if checkpoint_id:
                from pullbox.utilities.file_convert_recovery import checkpoint, held_path

                held = held_path(restore.output.path, checkpoint_id)
                await checkpoint(session, checkpoint_id, processed.before_state, staged)
        file = await guard_conversion(session, restore, before, after)
        restored = (
            publish_restore(restore, staged, session, held_path=held)
            if staged
            else ConversionFile.model_validate(immediate)
        )
    except BaseException:
        if staged and staged != restore.backup:
            _remove_unchanged(staged)
        raise
    if file is not None:
        if "initial_projection" in after:
            # Roll back only the proof written by this conversion, not later file settings.
            snapshot = dict(file.naming_snapshot or {})
            if before["initial_projection"] is None:
                snapshot.pop("initial_projection", None)
            else:
                snapshot["initial_projection"] = before["initial_projection"]
            file.naming_snapshot = snapshot
        flag = before.get("has_comicinfo")
        await _sync_converted_file_record(
            session,
            before_path=str(restore.output.path),
            after_path=str(restore.original),
            expected_file_id=file.id,
            verified_output=restored,
            restored_page_count=restore.pages,
            restore_has_comicinfo=flag if isinstance(flag, bool) else None,
        )
    if checkpoint_id:
        processed.after_state.update(
            restored=restored.model_dump(mode="json"),
            registration=registration(file) if file else None,
        )
    return ApplyResult(
        extra_logs=[
            RuntimeLogEntry(
                level="INFO",
                message=f"Restored original from trash: {restore.original.name}",
                file_path=str(restore.original),
                extra={
                    "previous_path": str(restore.output.path),
                    "updated_path": str(restore.original),
                },
            )
        ]
    )
