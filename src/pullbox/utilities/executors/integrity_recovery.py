"""Journal only the state changed by an Integrity Check or quarantine."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from pullbox.core.exceptions import ValidationError
from pullbox.models import Issue, IssueVariant, LibraryFile, LibraryFileVariant
from pullbox.models.issue import IssueStatus
from pullbox.models.library import FileFormat, LibraryFileStorageMode, MatchConfidence
from pullbox.services import db_check_continuity as continuity
from pullbox.services.file_variants import placement, recover_cover_choice
from pullbox.services.story_arc_sync_queue import enqueue_story_arc_sync_work
from pullbox.utilities.base_executor import ApplyResult, ItemResult
from pullbox.utilities.executors.rollback_files import (
    Restore,
    _remove_unchanged,
    publish_restore,
    stage,
    state,
)
from pullbox.utilities.executors.rollback_registration import check_root, guard_paths, registration

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.utilities.base_executor import ProcessedItem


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


async def restore_integrity(
    session: AsyncSession, item: dict[str, Any], processed: ProcessedItem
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
            if not file or registration(file) != before.get("registration"):
                raise ValidationError(
                    "The library file changed. The integrity report was left unchanged."
                )
            _restore_report(issue, before)
        return ApplyResult()

    restore = Restore.model_validate(processed.after_state["restore"])
    staged = (
        None if processed.after_state.get("restored") else await asyncio.to_thread(stage, restore)
    )
    try:
        await guard_paths(session, restore)
        await _restore_registration(session, before, restore)
        if staged:
            publish_restore(restore, staged, session)
        if "history" in before:
            restored = await session.get(LibraryFile, before["file_id"])
            if restored:
                await enqueue_story_arc_sync_work(session, restored)
    except BaseException:
        if staged and staged != restore.backup:
            _remove_unchanged(staged)
        raise
    return ApplyResult()
