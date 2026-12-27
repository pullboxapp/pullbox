"""Reverse only proven Database Check changes. Rollback never writes to the filesystem."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import joinedload

from pullbox.core.exceptions import ConfigurationError, ValidationError
from pullbox.core.library_file_ownership import build_file_identity_signature
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.issue_variant import LibraryFileVariant
from pullbox.models.library import FileFormat, LibraryFile, LibraryFileStorageMode, MatchConfidence
from pullbox.models.series import Series
from pullbox.services.db_check_files import apply_moves, proof, scan_scope
from pullbox.services.db_check_missing import DETAIL_FIELDS, file_details, ownership, release
from pullbox.services.file_variants import (
    follow_verified_placement,
    placement,
    recover_cover_choice,
)
from pullbox.services.library_mutation_coordination import (
    lock_file_mutation_admission,
    require_no_archive_publication,
)
from pullbox.services.rescan_ownership import can_manage
from pullbox.services.story_arc_sync_queue import enqueue_story_arc_sync_work
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation
from pullbox.utilities.models import ItemState, JobType, UtilityJob, UtilityJobItem

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.db_check_files import Scope


_CHANGED = "The library match or ownership changed. Run Database Check preview again."


async def recoverable_checks(db: AsyncSession, job_ids: list[str]) -> set[str]:
    """Only offer rollback when every applied action has server-side evidence."""
    if not job_ids:
        return set()
    item = UtilityJobItem
    ready = await db.scalars(
        select(item.job_id)
        .where(
            item.job_id.in_(job_ids),
            item.state == ItemState.COMPLETED,
            item.warning_message.is_(None),
        )
        .group_by(item.job_id)
        .having(func.min(case((item.after_state.not_in(["", "{}"]), 1), else_=0)) == 1)
    )
    return set(ready)


def _details(saved: dict[str, Any]) -> dict[str, Any]:
    details = {k: saved[k] for k in DETAIL_FIELDS}
    details["file_modified_at"] = datetime.fromisoformat(details["file_modified_at"])
    details["file_format"] = FileFormat(details["file_format"])
    return details


async def _restore_missing(
    db: AsyncSession, scope: Scope, receipt: dict[str, Any], issue: Issue, signature: dict[str, Any]
) -> None:
    path = Path(receipt["path"])
    occupied = await db.scalar(
        select(LibraryFile.id)
        .where(
            or_(
                LibraryFile.id == receipt["file_id"],
                LibraryFile.file_path == str(path),
                LibraryFile.issue_id == issue.id,
                LibraryFile.copy_issue_id == issue.id,
            )
        )
        .limit(1)
    )
    mode = LibraryFileStorageMode(receipt["storage"])
    rid = scope.root["id"]
    if (
        occupied is not None
        or issue.series.library_root_id != rid
        or (
            mode == LibraryFileStorageMode.MANAGED
            and not can_manage(path, issue.series.path or "", rid, scope.root)
        )
        or (mode == LibraryFileStorageMode.REFERENCED and not scope.root["reference"])
    ):
        raise ValidationError(_CHANGED)
    details = _details(receipt["details"])
    details.update(
        file_size=signature["size"],
        file_modified_at=datetime.fromtimestamp(
            signature["mtime_ns"] / 1e9, tz=details["file_modified_at"].tzinfo
        ),
    )
    file = LibraryFile(
        **details,
        id=receipt["file_id"],
        created_at=datetime.fromisoformat(receipt["created"]),
        issue_id=issue.id,
        library_root_id=rid,
        file_path=str(path),
        file_hash=receipt["digest"],
        storage_mode=mode,
        source_signature=signature,
        match_confidence=MatchConfidence(receipt["confidence"]),
        original_metadata=receipt["original_metadata"],
        naming_snapshot=receipt["naming_snapshot"],
    )
    issue.status = IssueStatus.OWNED
    db.add(file)
    await db.flush()
    await recover_cover_choice(db, file)
    await enqueue_story_arc_sync_work(db, file)


async def _undo_move(db: AsyncSession, scope: Scope, receipt: dict[str, Any]) -> None:
    move = receipt["move"]
    sid = receipt["series_id"]
    previous = move["current_path"]
    if (
        previous != move["target_path"]
        and await db.scalar(select(Series.id).where(Series.path == previous).limit(1)) is not None
    ):
        raise ValidationError(_CHANGED)
    reverse = dict(
        current_path=move["target_path"],
        target_path=previous,
        files=[dict(m, old=m["new"], new=m["old"]) for m in move["files"]],
    )
    if not await apply_moves(db, scope, sid, reverse):
        raise ValidationError(
            "Return the original files to their former paths first. No files were moved."
        )


async def _undo(db: AsyncSession, receipt: dict[str, Any]) -> None:
    scope = await scan_scope(db, receipt["folder"])
    await ensure_no_active_import_file_mutation(db)
    if scope.root != receipt["root"]:
        raise ValidationError(_CHANGED)
    kind = receipt["kind"]
    if kind == "repair":
        await _undo_move(db, scope, receipt)
        return
    path = Path(receipt["path"])
    signature = await asyncio.to_thread(proof, path) if scope.safe(path) else None
    if not signature or signature["content_digest"] != receipt["digest"]:
        raise ValidationError(
            "Restore the original file at its saved path first. Its checksum must match."
        )
    await lock_file_mutation_admission(db)
    await require_no_archive_publication(db, path, include_descendants=False)
    if await scan_scope(db, receipt["folder"]) != scope or any(
        signature.get(k) != v for k, v in build_file_identity_signature(path).items()
    ):
        raise ValidationError(_CHANGED)
    issue = None
    if kind in {"remove", "add"}:
        issue = await db.scalar(
            select(Issue)
            .options(joinedload(Issue.series))
            .where(Issue.id == receipt["owner"]["issue_id"])
            .with_for_update(of=Issue)
            .execution_options(populate_existing=True)
        )
        if not issue or not issue.series or ownership(issue) != receipt["owner"]:
            raise ValidationError(_CHANGED)
        if kind == "remove":
            await _restore_missing(db, scope, receipt, issue, signature)
            return
    file = await db.get(
        LibraryFile, receipt["file_id"], with_for_update=True, populate_existing=True
    )
    if (
        not file
        or file.file_path != str(path)
        or file.library_root_id != scope.root["id"]
        or placement(file) != receipt["placement"]
        or (file.file_hash and file.file_hash != receipt["digest"])
    ):
        raise ValidationError(_CHANGED)
    if kind == "add":
        if (
            not issue
            or file.issue_id != issue.id
            or await db.scalar(
                select(LibraryFileVariant.id).where(LibraryFileVariant.library_file_id == file.id)
            )
        ):
            raise ValidationError(
                "The issue or digital cover changed. Review it before removing this link."
            )
        await release(db, file, issue, receipt["digest"], IssueStatus(receipt["status"]))
    elif kind == "reindex" and file_details(file) == receipt["after"]:
        for field, value in _details(receipt["details"]).items():
            setattr(file, field, value)
        await follow_verified_placement(db, file, receipt["placement"])
    else:
        raise ValidationError(_CHANGED)


async def undo_item(db: AsyncSession, item: dict[str, Any]) -> None:
    """Read evidence from the original job, never from the submitted rollback payload."""
    child_item = await db.get(UtilityJobItem, item["id"])
    child = await db.get(UtilityJob, child_item.job_id) if child_item else None
    original = await db.get(UtilityJobItem, item["db_check_item"], with_for_update=True)
    parent = await db.get(UtilityJob, original.job_id) if original else None
    if (
        not child
        or not original
        or not parent
        or child.parent_job_id != parent.id
        or parent.job_type != JobType.DB_CHECK_CLEANUP
        or original.state != ItemState.COMPLETED
    ):
        raise ValidationError(_CHANGED)
    receipt = json.loads(original.after_state or "{}")
    if receipt.get("db_check") != 1:
        raise ValidationError("No verified Database Check recovery record is available.")
    try:
        await _undo(db, receipt)
    except (ConfigurationError, OSError, KeyError, ValueError) as exc:
        raise ValidationError(_CHANGED) from exc
    original.state = ItemState.ROLLED_BACK
