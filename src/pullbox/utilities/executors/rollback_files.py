"""Verify a utility backup and keep both copies recoverable until registration commits."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from contextlib import suppress
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from sqlalchemy import event

from pullbox.core.archive import inspect_archive_page_count
from pullbox.core.exceptions import ValidationError
from pullbox.core.file_publication import publish_file_without_overwrite
from pullbox.services.archive_metadata_publication import _fingerprint
from pullbox.services.library_conversion_files import (
    ConversionFile,
    check_directories,
    decode_plan,
    matches,
    verify_conversion_source,
)
from pullbox.utilities.base_executor import ItemResult, ProcessedItem

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def state(item: dict[str, Any], key: str) -> dict[str, Any]:
    value = item.get(key) or {}
    return json.loads(value) if isinstance(value, str) else value


def _verify(path: Path, digest: str, proof: ConversionFile | None = None) -> ConversionFile:
    if not digest or (proof and (proof.path != path or proof.digest != digest)):
        raise ValidationError("Rollback evidence is missing or inconsistent. Review both copies.")
    if proof and not matches(_fingerprint(path), proof.fingerprint):
        raise ValidationError("Converted output or backup changed; rollback was not applied.")
    actual = verify_conversion_source(path, None, Event())
    if actual.digest != digest:
        raise ValidationError("File checksum changed; rollback was not applied.")
    return actual


class Restore(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    original: Path
    backup: ConversionFile
    output: ConversionFile | None
    pages: int | None

    def check(self) -> None:
        for file in (self.backup, self.output):
            if file and (
                file.path.resolve() != file.path or _fingerprint(file.path) != file.fingerprint
            ):
                raise ValidationError("The files changed before rollback. Review both copies.")
        if self.original.resolve() != self.original or not self.original.parent.is_dir():
            raise ValidationError("The original folder is missing or linked.")
        if self.backup.path == self.original or (
            self.output and self.backup.path == self.output.path
        ):
            raise ValidationError("The backup must be separate from the library file.")
        if (not self.output or self.output.path != self.original) and _fingerprint(
            self.original
        ) is not None:
            raise ValidationError("The original location is occupied; rollback was not applied.")


def _prepare(before: dict[str, Any], after: dict[str, Any], quarantine: bool) -> Restore:
    original = Path(before["path"])
    output = None
    if quarantine:
        backup = _verify(Path(after["trash_path"]), after.get("file_hash") or "")
    else:
        if not after.get("original_path"):
            raise ValidationError("Rollback metadata missing original trash path")
        backup_path, output_path = Path(after["original_path"]), Path(after["path"])
        if _fingerprint(backup_path) is None:
            raise ValidationError("Original file missing from trash. Rollback was not applied.")
        if "conversion_plan" in after:
            plan = decode_plan(after["conversion_plan"])
            check_directories(plan)
            if plan.original.path != original:
                raise ValidationError("Conversion rollback paths disagree with their evidence.")
            expected = plan.output
            backup = _verify(backup_path, plan.original.digest, plan.backup)
        else:
            if not after.get("output_proof") or not after.get("source_digest"):
                raise ValidationError(
                    "No verified conversion checksums. Review both copies manually."
                )
            expected = ConversionFile.model_validate(after["output_proof"])
            backup = _verify(backup_path, after["source_digest"])
        output = _verify(output_path, expected.digest, expected)
    restore = Restore(
        original=original,
        backup=backup,
        output=output,
        pages=None if quarantine else inspect_archive_page_count(backup.path),
    )
    restore.check()
    return restore


def _remove_unchanged(file: ConversionFile) -> None:
    if _fingerprint(file.path) == file.fingerprint:
        file.path.unlink(missing_ok=True)


def _moved(source: ConversionFile, target: Path) -> ConversionFile:
    if _fingerprint(source.path) != source.fingerprint:
        raise ValidationError("The file changed before rollback.")
    publish_file_without_overwrite(source.path, target)
    fingerprint = _fingerprint(target)
    if not fingerprint or not matches(fingerprint, source.fingerprint):
        raise ValidationError("The restored file changed. Review the original and backup.")
    return ConversionFile(path=target, fingerprint=fingerprint, digest=source.digest)


def stage(restore: Restore, *, keep_backup: bool = False) -> ConversionFile:
    """Stage privately when crossing devices or retaining Trash through a restart."""
    backup = restore.backup
    if not keep_backup and backup.fingerprint[0] == restore.original.parent.stat().st_dev:
        return backup
    fd, name = tempfile.mkstemp(dir=restore.original.parent, prefix=".pullbox-restore-")
    os.close(fd)
    try:
        shutil.copy2(backup.path, name)
        return _verify(Path(name), backup.digest)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def publish_restore(
    restore: Restore,
    staged: ConversionFile,
    session: AsyncSession | None,
    *,
    held_path: Path | None = None,
) -> ConversionFile:
    """Move under the queue's short mutation lock. Undo moves on transaction failure."""
    restore.check()
    held = None
    if restore.output:
        path = restore.output.path
        held = _moved(
            restore.output, held_path or path.with_name(f".pullbox-rollback-{uuid4().hex}")
        )
    try:
        restored = _moved(staged, restore.original)
    except BaseException:
        if held and restore.output:
            _moved(held, restore.output.path)
        raise

    def cleanup(*_: Any) -> None:
        with suppress(OSError):
            if held:
                _remove_unchanged(held)
            if staged != restore.backup:
                _remove_unchanged(restore.backup)

    if session is None:
        cleanup()
    else:
        transaction = session.sync_session.get_transaction()
        committed = False

        def committed_restore(*_: Any) -> None:
            nonlocal committed
            committed = True

        def finish(_session: Any, ended: Any) -> None:
            if ended is not transaction:
                return
            if committed:
                cleanup()
                return
            if staged == restore.backup:
                _moved(restored, restore.backup.path)
            else:
                _remove_unchanged(restored)
            if held and restore.output:
                _moved(held, restore.output.path)

        event.listen(session.sync_session, "after_commit", committed_restore, once=True)
        event.listen(session.sync_session, "after_transaction_end", finish)
    return restored


def restore_item(
    item: dict[str, Any], context: dict[str, Any] | None, *, quarantine: bool = False
) -> ProcessedItem:
    item_id = str(item.get("id", "unknown"))
    try:
        before, after = state(item, "before_state"), state(item, "after_state")
        restore = _prepare(before, after, quarantine)
        result = ProcessedItem(
            item_id,
            ItemResult.COMPLETED,
            before_state={
                "path": after.get("path"),
                "library_file_id": after.get("library_file_id"),
            },
            after_state={"path": str(restore.original), "restore": restore.model_dump(mode="json")},
        )
        if (
            (context or {}).get("defer_restore")
            or after.get("registration")
            or before.get("registration")
        ):
            return result
        restored = publish_restore(restore, stage(restore), None)
        result.after_state["restored"] = restored.model_dump(mode="json")
        result.log_entries.append(
            ("INFO", f"Restored original from trash: {restore.original.name}", {})
        )
        if restore.output:
            result.log_entries.append(
                ("INFO", f"Removed converted output: {restore.output.path.name}", {})
            )
        return result
    except Exception as exc:
        message = f"Rollback failed: {exc}"
        return ProcessedItem(
            item_id, ItemResult.FAILED, error_message=message, log_entries=[("ERROR", message, {})]
        )
