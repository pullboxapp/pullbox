"""Commit-side admission for a confirmed, managed, damaged comic."""

from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import ValidationError
from pullbox.models import Issue, LibraryFile, LibraryFileVariant
from pullbox.models.issue import IssueStatus
from pullbox.models.issue_variant import IssueCoverRecovery
from pullbox.models.library import LibraryFileStorageMode
from pullbox.services import db_check_continuity as continuity
from pullbox.services.db_check_missing import require_single_file
from pullbox.services.issue_file_service import status_after_removal
from pullbox.services.library_disposal import VerifiedFile, dispose_files
from pullbox.utilities.executors.integrity_recovery import remember_quarantine
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation

_CHANGED = "File or ownership changed. Run Integrity Check again before moving it to Trash."


async def quarantine(
    db: AsyncSession,
    file: LibraryFile,
    issue: Issue,
    before: dict[str, Any],
    after: dict[str, Any],
    proof: str | None,
    trash: Path,
) -> None:
    path = Path(file.file_path)
    stamp = after.get("fingerprint")
    if (
        not proof
        or file.storage_mode != LibraryFileStorageMode.MANAGED
        or file.copy_issue_id is not None
        or issue.status != IssueStatus.OWNED
        or file.issue_id != issue.id
        or not stamp
        or not after.get("file_hash")
        or after["checksum_status"] != "matched"
        or after["archive_status"] != "corrupt"
    ):
        raise ValidationError(_CHANGED)
    verified = VerifiedFile(
        path, issue.id, file.library_root_id, after["file_hash"], tuple(stamp[:5])
    )

    async def validate_owner() -> None:
        # The removal journal is now reserved and the mutation lock is held.
        await ensure_no_active_import_file_mutation(db)
        await require_single_file(db, issue.id, file.id)
        if (await continuity.bindings(db, [issue.id])).get(issue.id) != proof:
            raise ValidationError(_CHANGED)
        if await db.scalar(
            select(IssueCoverRecovery.id).where(IssueCoverRecovery.issue_id == issue.id)
        ):
            raise ValidationError("Review the pending digital cover recovery before quarantine.")
        before["history"] = await continuity.history(db, file.id)
        before["file_id"] = file.id
        await remember_quarantine(db, file, before)
        if not before.get("cover_decision") and await db.scalar(
            select(LibraryFileVariant.id).where(LibraryFileVariant.library_file_id == file.id)
        ):
            raise ValidationError("Review the changed digital cover before quarantine.")

    targets = await dispose_files(
        db, [file], trash=trash, verified={file.id: verified}, before_detach=validate_owner
    )
    await db.flush()
    choice = before.get("cover_decision")
    if choice:
        saved = await db.scalar(
            select(IssueCoverRecovery).where(IssueCoverRecovery.issue_id == issue.id)
        )
        # Managed deletion validates the choice against current listings and
        # converts legacy listing proofs to stable variant evidence.
        if (
            not saved
            or saved.variant_id != choice["variant_id"]
            or saved.file_hash != verified.checksum
        ):
            raise ValidationError("Review the digital cover before quarantine.")
    issue.status = status_after_removal(issue)
    before["status_after_quarantine"] = issue.status.value
    await db.delete(file)
    await continuity.remember(db, before, [issue.id])
    after.update(action="quarantine", trash_path=str(targets[path]))
