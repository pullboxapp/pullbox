"""Journal only the state changed by an Integrity Check or quarantine."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from pullbox.core.exceptions import ValidationError
from pullbox.models import Issue, IssueVariant, LibraryFile, LibraryFileVariant
from pullbox.models.issue import IssueStatus
from pullbox.models.library import FileFormat, LibraryFileStorageMode, MatchConfidence
from pullbox.services import db_check_continuity as continuity
from pullbox.services.archive_metadata_publication import _fingerprint
from pullbox.services.deletion_recovery import ephemeral
from pullbox.services.file_variants import placement, recover_cover_choice
from pullbox.services.library_conversion_files import ConversionFile, matches
from pullbox.services.story_arc_sync_queue import enqueue_story_arc_sync_work
from pullbox.utilities.base_executor import ApplyResult, ItemResult, ProcessedItem
from pullbox.utilities.executors.rollback_files import (
    Restore,
    _remove_unchanged,
    _verify,
    publish_restore,
    stage,
    state,
)
from pullbox.utilities.executors.rollback_registration import check_root, guard_paths, registration
from pullbox.utilities.integrity_receipts import NO_RECEIPT, report_stamp
from pullbox.utilities.models import ItemState, UtilityJobItem


async def remember_quarantine(
    session: AsyncSession, file: LibraryFile, before: dict[str, Any]
) -> None:
    await session.refresh(file, attribute_names=["original_metadata"])
    snapshot = before["library_file_snapshot"]
    snapshot.update(
        created_at=file.created_at.isoformat(),
        page_count=file.page_count,
        naming_snapshot=file.naming_snapshot,
        original_metadata=file.original_metadata,
    )
    decision = await session.scalar(
        select(LibraryFileVariant).where(LibraryFileVariant.library_file_id == file.id)
    )
    if decision is not None and decision.placement == placement(file):
        before["cover_decision"] = {
            "variant_id": decision.variant_id,
            "evidence": decision.evidence,
            "placement": decision.placement,
            "revision": decision.revision,
        }


async def _checked_issue(
    session: AsyncSession,
    before: dict[str, Any],
    quarantine: bool,
) -> Issue | None:
    snapshot = before.get("issue_snapshot")
    if not snapshot:
        return None
    issue = await session.get(Issue, snapshot["id"], with_for_update=True)
    if (
        not issue
        or not before.get("checked_at")
        or issue.integrity_checked_at != before["checked_at"]
        or report_stamp(issue) != before.get("saved_report")
        or (quarantine and issue.status != before.get("status_after_quarantine"))
    ):
        raise ValidationError("The issue or integrity report changed. Review it before rollback.")
    return issue


def _restore_report(issue: Issue, before: dict[str, Any]) -> None:
    snapshot = before["issue_snapshot"]
    issue.integrity_status = snapshot["integrity_status"]
    issue.integrity_checked_at = snapshot["integrity_checked_at"]
    issue.integrity_details = snapshot["integrity_details"]


async def _restore_registration(
    session: AsyncSession, before: dict[str, Any], restore: Restore
) -> None:
    snapshot = before.get("library_file_snapshot")
    if not snapshot:
        return
    issue = await _checked_issue(session, before, True)
    if issue and "continuity" in before:
        await continuity.require_current(session, [issue.id], before["continuity"])
    if (
        snapshot["storage_mode"] != LibraryFileStorageMode.MANAGED.value
        or snapshot["file_path"] != str(restore.original)
        or snapshot["issue_id"] != (issue.id if issue else None)
        or await session.get(LibraryFile, snapshot["id"]) is not None
        or (
            issue
            and await session.scalar(
                select(LibraryFile.id).where(
                    (LibraryFile.issue_id == issue.id) | (LibraryFile.copy_issue_id == issue.id)
                )
            )
        )
    ):
        raise ValidationError("The quarantined file or issue has a new owner. Review the library.")
    await check_root(session, snapshot["library_root_id"], restore.original)
    file = LibraryFile(
        **{
            **snapshot,
            "created_at": datetime.fromisoformat(snapshot["created_at"]),
            "file_modified_at": datetime.fromisoformat(snapshot["file_modified_at"]),
            "file_format": FileFormat(snapshot["file_format"]),
            "storage_mode": LibraryFileStorageMode.MANAGED,
            "match_confidence": MatchConfidence(snapshot["match_confidence"]),
        }
    )
    session.add(file)
    if issue:
        issue.status = IssueStatus(before["issue_snapshot"]["status"])
        _restore_report(issue, before)
    await session.flush()
    choice = before.get("cover_decision")
    if "history" in before:
        await continuity.restore_history(session, before)
        if choice:
            await recover_cover_choice(session, file, verified_restore_digest=restore.backup.digest)
            await session.flush()
            restored = await session.scalar(
                select(LibraryFileVariant.variant_id).where(
                    LibraryFileVariant.library_file_id == file.id
                )
            )
            if restored != choice["variant_id"]:
                raise ValidationError("Review the digital cover before restoring this issue.")
        return
    if choice and choice["placement"] == placement(file):
        if choice["variant_id"] is not None:
            variant = await session.get(IssueVariant, choice["variant_id"])
            if not variant or variant.issue_id != file.issue_id:
                choice = {**choice, "variant_id": None}
        session.add(LibraryFileVariant(library_file_id=file.id, **choice))
        await session.flush()


async def _checkpoint(
    db: AsyncSession, queued: dict[str, Any], staged: ConversionFile, restore: Restore
) -> None:
    """Persist only evidence, never pending registration or queue completion."""
    engine = db.bind
    if not isinstance(engine, AsyncEngine):
        raise ValidationError(NO_RECEIPT)
    if ephemeral(engine):
        return
    payload = dict(queued)
    child_id = payload.pop("id")
    payload["publishing"] = {
        "name": staged.path.name,
        "staged": staged.fingerprint,
        "backup": restore.backup.fingerprint,
    }
    async with AsyncSession(engine) as journal, journal.begin():
        updated = await journal.scalar(
            update(UtilityJobItem)
            .where(UtilityJobItem.id == child_id, UtilityJobItem.state == ItemState.IN_PROGRESS)
            .values(before_state=json.dumps(payload))
            .returning(UtilityJobItem.id)
        )
        if not updated:
            raise ValidationError(NO_RECEIPT)


def interrupted_publication(queued: dict[str, Any], saved: dict[str, Any]) -> ProcessedItem | None:
    intent = queued.get("publishing")
    if not intent or saved["after_state"]["action"] != "quarantine":
        return None
    original = Path(saved["before_state"]["path"])
    after = saved["after_state"]
    try:
        name = intent["name"]
        if not name.startswith(".pullbox-restore-") or Path(name).name != name:
            raise ValidationError(NO_RECEIPT)
        private = original.with_name(name)
        published = _fingerprint(original) is not None
        if not published and _fingerprint(private) is None:
            # The normal transaction compensation already removed the stage.
            return None
        digest = after["file_hash"]
        # An exclusive rename changes ctime. A different inode, even with the
        # same digest, is not the file staged by this rollback.
        backup = _verify(Path(after["trash_path"]), digest)
        candidate = _verify(original if published else private, digest)
        expected = tuple(intent["staged"])
        if (
            backup.fingerprint != tuple(intent["backup"])
            or not matches(candidate.fingerprint, expected)
            or (published and _fingerprint(private) is not None)
            or (not published and candidate.fingerprint != expected)
        ):
            raise ValidationError(NO_RECEIPT)
        restore = Restore(original=original, backup=backup, output=None, pages=None)
        return ProcessedItem(
            queued["id"],
            ItemResult.COMPLETED,
            after_state={
                "path": str(original),
                "restore": restore.model_dump(mode="json"),
                ("restored" if published else "staged"): candidate.model_dump(mode="json"),
            },
        )
    except Exception:
        return ProcessedItem(
            queued["id"],
            ItemResult.FAILED,
            error_message="Could not verify the interrupted restore. Review both copies.",
        )


async def restore_integrity(
    session: AsyncSession,
    item: dict[str, Any],
    processed: ProcessedItem,
    *,
    queued: dict[str, Any] | None = None,
) -> ApplyResult:
    if processed.result != ItemResult.COMPLETED:
        return ApplyResult()
    before = state(item, "before_state")
    if state(item, "after_state").get("action") != "quarantine":
        # A report never owned the file, issue status or any other metadata.
        issue = await _checked_issue(session, before, False)
        if issue:
            file = await session.get(
                LibraryFile, before["library_file_snapshot"]["id"], with_for_update=True
            )
            after = state(item, "after_state")
            stamp = after.get("fingerprint")
            path = Path(before["path"])
            if (
                not file
                or registration(file) != before.get("registration")
                or path.resolve() != path
                or (not stamp and after.get("status") != "missing")
                or _fingerprint(path) != (tuple(stamp) if stamp else None)
            ):
                raise ValidationError(
                    "The library file changed. The integrity report was left unchanged."
                )
            _restore_report(issue, before)
        return ApplyResult()

    if not queued:
        raise ValidationError(NO_RECEIPT)
    restore = Restore.model_validate(processed.after_state["restore"])
    resumed = processed.after_state.get("restored")
    staged = None
    try:
        if prior := processed.after_state.get("staged"):
            staged = ConversionFile.model_validate(prior)
        elif not resumed:
            staged = await asyncio.to_thread(stage, restore, keep_backup=True)
            await _checkpoint(session, queued, staged, restore)
        await guard_paths(session, restore)
        await _restore_registration(session, before, restore)
        if staged:
            publish_restore(restore, staged, session)
        else:
            published = ConversionFile.model_validate(resumed)
            backup = restore.backup
            if (
                _fingerprint(restore.original) != published.fingerprint
                or _fingerprint(backup.path) != backup.fingerprint
                or restore.original.resolve() != restore.original
                or backup.path.resolve() != backup.path
            ):
                raise ValidationError("File changed during recovery. Review both copies.")

            def cleanup(*_: Any) -> None:
                with suppress(OSError):
                    _remove_unchanged(backup)

            event.listen(session.sync_session, "after_commit", cleanup, once=True)
        if "history" in before:
            restored = await session.get(LibraryFile, before["file_id"])
            if restored:
                await enqueue_story_arc_sync_work(session, restored)
    except BaseException:
        if staged and staged != restore.backup:
            _remove_unchanged(staged)
        raise
    return ApplyResult()
