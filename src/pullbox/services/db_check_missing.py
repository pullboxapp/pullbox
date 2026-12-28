"""Release a missing registration only. Never move, trash or unlink anything on disk."""

from __future__ import annotations

import os
import re
from collections import Counter
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import or_, select
from sqlalchemy.orm import joinedload, undefer

from pullbox.core.exceptions import ValidationError
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.issue_variant import IssueCoverRecovery, LibraryFileVariant
from pullbox.models.library import LibraryFile, LibraryFileStorageMode
from pullbox.services import db_check_continuity as continuity
from pullbox.services.db_check_files import scan_scope
from pullbox.services.file_variants import placement, remember_cover_choices
from pullbox.services.issue_file_service import status_after_removal
from pullbox.services.library_disposal import VerifiedFile
from pullbox.services.library_mutation_coordination import (
    lock_file_mutation_admission,
    require_no_archive_publication,
)
from pullbox.services.rescan_checksums import current_digest, digest_evidence
from pullbox.services.rescan_ownership import missing
from pullbox.services.story_arc_reacquisition import detach_arc_sources
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.db_check_files import Scope


def ownership(issue: Issue) -> dict[str, Any]:
    return dict(
        issue_id=issue.id,
        number=issue.effective_issue_number_text,
        created=issue.created_at.isoformat(),
        series_id=issue.series_id,
        series_created=issue.series.created_at.isoformat(),
        series_path=issue.series.path,
        monitored=issue.series.monitored,
        manual_skip=issue.manual_skip,
        status=issue.status.value,
    )


def _removal(
    scope: Scope, file: LibraryFile, issue: Issue, digest: str | None
) -> dict[str, Any] | None:
    path = Path(file.file_path)
    if (
        not digest
        or not re.fullmatch("[a-f0-9]{64}", digest)
        or scope.folder != Path(scope.root["path"])
        or not scope.safe(path)
        or not missing(path)
        or not path.parent.is_dir()
        or path.parent == scope.folder
        or not os.access(path.parent, os.R_OK | os.X_OK)
        or not issue.series
        or issue.status != IssueStatus.OWNED
        or issue.series.library_root_id != scope.root["id"]
        or file.library_root_id != scope.root["id"]
        or file.issue_id != issue.id
        or file.copy_issue_id is not None
        or (
            file.storage_mode == LibraryFileStorageMode.MANAGED
            and (
                not scope.root["manage"]
                or not issue.series.path
                or Path(issue.series.path) == scope.folder
                or not scope.safe(Path(issue.series.path))
                or not path.is_relative_to(issue.series.path)
            )
        )
        or (file.storage_mode == LibraryFileStorageMode.REFERENCED and not scope.root["reference"])
    ):
        return None
    folder = path.parent.stat()
    return dict(
        **ownership(issue),
        root_id=file.library_root_id,
        placement=placement(file),
        storage=file.storage_mode.value,
        digest=digest,
        # The browser round-trips this evidence; nanoseconds exceed JS integer precision.
        parent=[str(folder.st_dev), str(folder.st_ino), str(folder.st_mtime_ns)],
        next_status=status_after_removal(issue).value,
    )


async def removal_options(
    db: AsyncSession,
    scope: Scope,
    files: list[LibraryFile],
    absent: list[LibraryFile],
    possible_moves: set[int],
) -> dict[int, dict[str, Any]]:
    """A disconnected folder or another possible copy is not an individual missing file."""
    counts = Counter(f.issue_id or f.copy_issue_id for f in files)
    candidates = [
        f for f in absent if f.issue_id and counts[f.issue_id] == 1 and f.id not in possible_moves
    ]
    if not candidates:
        return {}
    digests, _ = await digest_evidence(db, files)
    duplicates = Counter(digests.values())
    issues = {
        i.id: i
        for i in await db.scalars(
            select(Issue)
            .options(joinedload(Issue.series))
            .where(Issue.id.in_([f.issue_id for f in candidates]))
        )
    }
    proofs = await continuity.bindings(db, issues)
    options = {}
    for f in candidates:
        issue = issues.get(f.issue_id or 0)
        if not issue or duplicates[digests[f.id]] != 1:
            continue
        if choice := _removal(scope, f, issue, digests[f.id]):
            choice["continuity"] = continuity.stamp(proofs, [issue.id])
            options[f.id] = choice
    # Hash original metadata only for records that can actually be removed.
    for group in batched(options, 400):
        records = await db.stream(
            select(LibraryFile.id, LibraryFile.original_metadata)
            .where(LibraryFile.id.in_(group))
            .execution_options(yield_per=8)
        )
        async for file_id, original in records:
            options[file_id]["original"] = continuity.fingerprint(original)
    return options


async def require_single_file(db: AsyncSession, issue_id: int, file_id: int) -> None:
    other = await db.scalar(
        select(LibraryFile.id)
        .where(
            LibraryFile.id != file_id,
            or_(LibraryFile.issue_id == issue_id, LibraryFile.copy_issue_id == issue_id),
        )
        .limit(1)
    )
    if other is not None:
        raise ValidationError("This issue has another registered copy. Review the files first.")


async def release(
    db: AsyncSession, file: LibraryFile, issue: Issue, digest: str, status: IssueStatus
) -> None:
    """The registration goes away. The issue, chapter and physical files stay."""
    await require_single_file(db, issue.id, file.id)
    if await db.scalar(
        select(IssueCoverRecovery.id).where(IssueCoverRecovery.issue_id == issue.id)
    ):
        raise ValidationError("A cover recovery is already pending for this issue.")
    evidence = {}
    if file.storage_mode == LibraryFileStorageMode.MANAGED:
        evidence[file.id] = VerifiedFile(
            Path(file.file_path), issue.id, file.library_root_id, digest, None
        )
        await remember_cover_choices(db, {file.id: digest})
    decision = await db.scalar(
        select(LibraryFileVariant).where(LibraryFileVariant.library_file_id == file.id)
    )
    if decision:
        await db.flush()
        saved = await db.scalar(
            select(IssueCoverRecovery).where(IssueCoverRecovery.issue_id == issue.id)
        )
        if (
            not saved
            or saved.variant_id != decision.variant_id
            or saved.evidence != decision.evidence
        ):
            raise ValidationError("Review the digital cover before removing this registration.")
    await detach_arc_sources(db, [file.id], evidence, saved_checksum_only=True)
    await db.delete(file)
    issue.status = status
    await db.flush()


async def remove_missing(
    db: AsyncSession, scope: Scope, item: dict[str, Any], receipt: dict[str, Any]
) -> None:
    expected = item["context"]
    path = Path(item["file_path"])
    await lock_file_mutation_admission(db)
    await ensure_no_active_import_file_mutation(db)
    await require_no_archive_publication(db, path, include_descendants=False)
    issue = await db.scalar(
        select(Issue)
        .options(joinedload(Issue.series))
        .where(Issue.id == expected["issue_id"])
        .with_for_update(of=Issue)
        .execution_options(populate_existing=True)
    )
    file = await db.scalar(
        select(LibraryFile)
        .options(undefer(LibraryFile.original_metadata))
        .where(LibraryFile.id == item["record_id"])
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        not file
        or not issue
        or file.file_path != str(path)
        or await scan_scope(db, str(scope.folder)) != scope
        or continuity.fingerprint(file.original_metadata) != expected.get("original")
        or _removal(scope, file, issue, await current_digest(db, file))
        != {k: v for k, v in expected.items() if k not in {"original", "continuity"}}
    ):
        raise ValidationError("The registration changed. Run preview again.")
    await continuity.require_current(db, [issue.id], expected.get("continuity"))
    receipt.update(
        history=await continuity.history(db, file.id),
        original_metadata=file.original_metadata,
        naming_snapshot=file.naming_snapshot,
        confidence=file.match_confidence,
        created=file.created_at.isoformat(),
        details=file_details(file),
        digest=expected["digest"],
        storage=file.storage_mode,
        file_id=file.id,
        path=file.file_path,
    )
    await release(db, file, issue, expected["digest"], status_after_removal(issue))
    receipt["cover"] = await db.scalar(
        select(IssueCoverRecovery.variant_id).where(IssueCoverRecovery.issue_id == issue.id)
    )
    receipt["owner"] = ownership(issue)
    await continuity.remember(db, receipt, [issue.id])
    if not missing(path):
        raise ValidationError("File returned. Run preview again.")


DETAIL_FIELDS = (
    "file_name",
    "file_size",
    "page_count",
    "file_modified_at",
    "file_format",
    "parsed_series",
    "parsed_issue_number",
    "parsed_year",
    "parsed_publisher",
    "has_comicinfo",
)


def file_details(file: LibraryFile) -> dict[str, Any]:
    return {
        **{k: getattr(file, k) for k in DETAIL_FIELDS},
        "file_modified_at": file.file_modified_at.isoformat(),
    }
