"""Recover expected output hashes from completed, still-bound library conversions."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from pullbox.core.exceptions import ValidationError
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import FileFormat, LibraryFile, LibraryFileStorageMode, LibraryRoot
from pullbox.models.library_conversion import LibraryConversion
from pullbox.models.series import Series
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class ConversionReceipt:
    file_id: int
    series_id: int
    issue_id: int
    root_id: int
    path: str
    size: int
    pages: int
    original: str
    digest: str
    operation: str
    evidence: str
    created: datetime


def _receipt(row: Any) -> ConversionReceipt | None:
    from pullbox.services.library_conversion_files import decode_plan

    file: LibraryFile = row.LibraryFile
    if row.active or row.state != "complete":
        return None
    if row.item_id and (
        row.job_type not in (JobType.MASS_CONVERT_PIPELINE, JobType.FILE_CONVERT)
        or row.job_state != JobState.COMPLETED
        or row.item_state != ItemState.COMPLETED
    ):
        return None
    try:
        plan = decode_plan(row.plan_json)
        binding, output = plan.binding, plan.output
        modified = datetime.fromtimestamp(output.fingerprint[3] / 1e9, UTC)
    except (OSError, OverflowError, RuntimeError, ValueError, ValidationError):
        return None
    # Device and inode can change across mounts. This is an expected digest,
    # not proof of the current bytes; each consumer still verifies the file.
    signature = file.source_signature or {}
    if (
        file.issue_id is None
        or not isinstance(signature, dict)
        or signature.get("content_digest") not in (None, plan.original.digest, output.digest)
        or binding.file_id != file.id
        or binding.issue_id != file.issue_id
        or binding.root_id != file.library_root_id
        or binding.root_path != row.root_path
        or binding.expected_digest not in (None, plan.original.digest)
        or plan.original.digest != plan.backup.digest
        or str(output.path) != file.file_path
        or output.fingerprint[2] != file.file_size
        or modified != file.file_modified_at
        or file.created_at > row.recorded
    ):
        return None
    return ConversionReceipt(
        file.id,
        row.series_id,
        file.issue_id,
        file.library_root_id,
        file.file_path,
        file.file_size,
        file.page_count or 0,
        plan.original.digest,
        output.digest,
        row.operation_id,
        hashlib.sha256(row.plan_json.encode()).hexdigest(),
        file.created_at,
    )


async def conversion_records(
    session: AsyncSession, file_ids: list[int] | None = None
) -> dict[int, ConversionReceipt]:
    """Never infer ownership from a path, an old utility result or an integrity scan."""
    if file_ids == []:
        return {}
    other = aliased(LibraryFile)
    stmt = (
        select(
            LibraryFile,
            Issue.series_id,
            LibraryRoot.path.label("root_path"),
            LibraryConversion.created_at.label("recorded"),
            LibraryConversion.plan_json,
            LibraryConversion.operation_id,
            LibraryConversion.state,
            LibraryConversion.active,
            UtilityJobItem.id.label("item_id"),
            UtilityJobItem.state.label("item_state"),
            UtilityJob.job_type,
            UtilityJob.state.label("job_state"),
        )
        .select_from(LibraryConversion)
        .join(LibraryFile, LibraryFile.id == LibraryConversion.library_file_id)
        .join(LibraryRoot, LibraryRoot.id == LibraryFile.library_root_id)
        .join(Issue, Issue.id == LibraryFile.issue_id)
        .join(Series, Series.id == Issue.series_id)
        .outerjoin(
            UtilityJobItem,
            UtilityJobItem.id == func.replace(LibraryConversion.operation_id, "-", ""),
        )
        .outerjoin(UtilityJob, UtilityJob.id == UtilityJobItem.job_id)
        .where(
            LibraryFile.file_hash.is_(None),
            LibraryFile.storage_mode == LibraryFileStorageMode.MANAGED,
            LibraryFile.file_format == FileFormat.CBZ,
            Issue.status == IssueStatus.OWNED,
            Series.library_root_id == LibraryRoot.id,
            LibraryRoot.enabled.is_(True),
            LibraryRoot.allow_managed_writes.is_(True),
            ~select(other.id)
            .where(other.issue_id == LibraryFile.issue_id, other.id != LibraryFile.id)
            .exists(),
            ~select(ArchiveMetadataPublication.id)
            .where(ArchiveMetadataPublication.library_file_id == LibraryFile.id)
            .exists(),
            LibraryConversion.state.not_in(("abandoned", "intended")),
        )
    )
    if file_ids is not None:
        stmt = stmt.where(LibraryFile.id.in_(file_ids))
    records: dict[int, ConversionReceipt] = {}
    seen: set[int] = set()
    for row in await session.execute(stmt):
        fid = row.LibraryFile.id
        if fid in seen:
            records.pop(fid, None)
        elif receipt := _receipt(row):
            records[fid] = receipt
        seen.add(fid)
    return records
