"""Corroborate a deferred ComicInfo write without changing import rollback evidence."""

from __future__ import annotations

import re
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from zipfile import BadZipFile, ZipFile

from sqlalchemy import String, cast, select
from sqlalchemy.orm import aliased

from pullbox.core.import_file_edition import saved_publication
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication
from pullbox.models.import_job import (
    ImportControlRequest,
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportFileHandlingMode,
    ImportJob,
    ImportJobAction,
    ImportJobActionStatus,
    ImportJobLog,
    ImportJobStatus,
    ImportSeriesStatus,
    ImportSourceType,
)
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import FileFormat, LibraryFile, LibraryFileStorageMode
from pullbox.models.library_conversion import LibraryConversion
from pullbox.models.series import Series
from pullbox.services.conversion_history import ConversionReceipt, conversion_records

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class Enrichment:
    file_id: int
    series_id: int
    issue_id: int
    job_id: int
    imported_id: int
    root_id: int
    path: str
    size: int
    modified: datetime
    original: str
    digest: str | None
    pages: int
    cv_id: int | None
    series_cv_id: int | None
    completed: datetime

    def matches_stat(self, signature: dict[str, int | str]) -> bool:
        return (
            signature["resolved_path"] == self.path
            and signature["size"] == self.size
            and datetime.fromtimestamp(int(signature["mtime_ns"]) / 1e9, UTC) == self.modified
        )


def _digest(signature: Any, path: str) -> str | None:
    if (
        not isinstance(signature, dict)
        or signature.get("schema_version") != 1
        or signature.get("resolved_path") != path
        or signature.get("content_digest_algorithm") != "sha256"
        or type(signature.get("size")) is not int
        or type(signature.get("mtime_ns")) is not int
    ):
        return None
    digest = signature.get("content_digest")
    return digest if isinstance(digest, str) and re.fullmatch("[a-f0-9]{64}", digest) else None


async def registered_file_digest(
    session: AsyncSession, file: LibraryFile, *, pending_id: int | None
) -> str | None:
    """Never use an original placement signature to bypass a writer's own receipt."""
    if file.file_hash:
        return file.file_hash
    signature = file.source_signature
    digest = _digest(signature, file.file_path)
    if not digest or not signature or signature["size"] != file.file_size:
        return None
    published = select(ArchiveMetadataPublication.id).where(
        ArchiveMetadataPublication.library_file_id == file.id
    )
    if pending_id is not None:
        # The final check runs after the current write reserved its own intent.
        published = published.where(ArchiveMetadataPublication.id != pending_id)
    writers = await session.execute(
        select(
            select(ImportedFile.id).where(ImportedFile.library_file_id == file.id).exists(),
            select(LibraryConversion.id)
            .where(LibraryConversion.library_file_id == file.id)
            .exists(),
            published.exists(),
        )
    )
    return None if any(writers.one()) else digest


async def shared_edition_digests(session: AsyncSession, series: Series) -> dict[str, str]:
    """Find exact placements belonging to other editions in this series folder."""
    if not series.path or series.library_root_id is None:
        return {}
    rows = await session.execute(
        select(
            LibraryFile.file_path,
            Issue.id,
            LibraryFile.naming_snapshot,
            LibraryFile.file_hash,
            LibraryFile.source_signature,
        )
        .select_from(Series)
        .join(Issue, Issue.series_id == Series.id)
        .join(LibraryFile, LibraryFile.issue_id == Issue.id)
        .where(
            Series.id != series.id,
            Series.path == series.path,
            Series.library_root_id == series.library_root_id,
            Issue.status == IssueStatus.OWNED,
            LibraryFile.library_root_id == series.library_root_id,
            LibraryFile.storage_mode == LibraryFileStorageMode.MANAGED,
        )
    )
    digests = {}
    for path, issue_id, snapshot, file_hash, signature in rows:
        digest = file_hash or _digest(signature, path)
        if digest and saved_publication(snapshot, issue_id):
            digests[path] = digest
    return digests


def _receipt(row: Any) -> Enrichment | None:
    file: LibraryFile = row.LibraryFile
    action, details = row.payload, row.details
    path = file.file_path
    placed = file.source_signature
    original = _digest(placed, path)
    if (
        not original
        or not isinstance(action, dict)
        or action.get("imported_file_id") != row.imported_id
        or action.get("library_file_id") != file.id
        or action.get("destination_path") != path
        or action.get("destination_signature") != placed
        or action.get("storage_mode") != "managed"
        or action.get("embedded_comicinfo_enrichment_deferred") is not True
        or "metadata_publication" in action
        or not isinstance(details, dict)
        or details.get("reason") != "deferred_during_import"
        or details.get("status") != "complete"
        or details.get("issue_id") != file.issue_id
        or details.get("issue_cv_id") != row.cv_id
        or details.get("library_file_id") != file.id
        or details.get("artifact_path", path) != path
    ):
        return None
    try:
        completed = datetime.fromisoformat(details["completed_at"])
        if completed.tzinfo is None:
            return None
    except (KeyError, TypeError, ValueError):
        return None

    output = details.get("output_signature")
    digest = _digest(output, path)
    if "output_signature" in details:
        # A malformed or stale signed output is never a legacy approval candidate.
        if not isinstance(output, dict) or not digest or output["mtime_ns"] < placed["mtime_ns"]:
            return None
        try:
            if datetime.fromtimestamp(output["mtime_ns"] / 1e9, UTC) != file.file_modified_at:
                return None
        except (OSError, OverflowError, ValueError):
            return None
        if output["size"] != file.file_size:
            return None
    elif not _legacy_registration(row, completed):
        return None

    return Enrichment(
        file.id,
        row.series_id,
        row.issue_id,
        row.job_id,
        row.imported_id,
        file.library_root_id,
        path,
        file.file_size,
        file.file_modified_at,
        original,
        digest,
        file.page_count or 0,
        row.cv_id,
        row.series_cv_id,
        completed,
    )


def _legacy_registration(row: Any, completed: datetime) -> bool:
    """Missing proof is reviewable only for a documented, same-copy legacy write."""
    file: LibraryFile = row.LibraryFile
    naming = file.naming_snapshot or {}
    if not isinstance(naming, dict):
        return False
    member, parent = naming.get("issue"), naming.get("series")
    return bool(
        row.match_method == "comicvine_id"
        and row.payload.get("converted") is False
        and row.payload.get("transfer_method") == "copy"
        and row.payload.get("embedded_comicinfo_updated") is True
        and row.cv_id
        and row.series_cv_id
        and row.cv_id == row.imported_cv_id == row.matched_cv_id
        and row.series_cv_id == row.parent_cv_id
        and file.file_format == FileFormat.CBZ
        and file.has_comicinfo
        and file.page_count
        and file.page_count >= 2
        and naming.get("target_path") == file.file_path
        and isinstance(member, dict)
        and isinstance(parent, dict)
        and parent.get("id") == row.series_id
        and parent.get("comicvine_id") == row.series_cv_id
        and parent.get("library_root_id") == file.library_root_id
        and member.get("id") == file.issue_id
        and member.get("comicvine_id") == row.cv_id
        and member.get("issue_number_text") == row.number
        and file.source_signature["mtime_ns"] < file.file_modified_at.timestamp() * 1e9
        and 0 <= (completed - file.file_modified_at).total_seconds() < 1
    )


async def enrichment_records(
    session: AsyncSession, file_ids: list[int] | None = None
) -> dict[int, Enrichment]:
    """Only the unambiguous journal of the original registration may supply a successor."""
    if file_ids == []:
        return {}
    other = aliased(LibraryFile)
    stmt = (
        select(
            LibraryFile,
            Issue.id.label("issue_id"),
            Issue.series_id,
            Issue.comicvine_id.label("cv_id"),
            Issue.issue_number_text.label("number"),
            Series.comicvine_id.label("series_cv_id"),
            ImportedSeries.cv_id.label("parent_cv_id"),
            ImportedFile.id.label("imported_id"),
            ImportedFile.import_job_id.label("job_id"),
            ImportedFile.comicvine_issue_id.label("imported_cv_id"),
            ImportedFile.matched_issue_cv_id.label("matched_cv_id"),
            ImportedFile.match_method,
            ImportedFile.diagnostics["comicinfo_enrichment"].label("details"),
            ImportJobAction.payload,
        )
        .select_from(LibraryFile)
        .join(Issue, Issue.id == LibraryFile.issue_id)
        .join(Series, Series.id == Issue.series_id)
        .join(ImportedFile, ImportedFile.library_file_id == LibraryFile.id)
        .join(ImportedSeries, ImportedSeries.id == ImportedFile.import_series_id)
        .join(ImportJob, ImportJob.id == ImportedFile.import_job_id)
        .join(ImportJobAction, ImportJobAction.import_job_id == ImportJob.id)
        .where(
            LibraryFile.storage_mode == LibraryFileStorageMode.MANAGED,
            LibraryFile.file_hash.is_(None),
            ~select(other.id)
            .where(other.issue_id == LibraryFile.issue_id, other.id != LibraryFile.id)
            .exists(),
            Issue.status == IssueStatus.OWNED,
            ImportedFile.status == ImportedFileStatus.IMPORTED,
            ImportedFile.matched_issue_id == Issue.id,
            ImportedFile.diagnostics["comicinfo_enrichment"]["status"].as_string() == "complete",
            ImportedSeries.series_id == Series.id,
            ImportedSeries.import_job_id == ImportJob.id,
            ImportedSeries.status == ImportSeriesStatus.IMPORTED,
            ImportJob.status == ImportJobStatus.COMPLETED,
            ImportJob.control_request == ImportControlRequest.NONE,
            ImportJob.source_type == ImportSourceType.FILESYSTEM,
            ImportJob.file_handling_mode == ImportFileHandlingMode.MANAGED_COPY,
            ImportJob.update_embedded_comicinfo_from_match.is_(True),
            ImportJobAction.phase == "import",
            ImportJobAction.action_type == "library_file_registered",
            ImportJobAction.status == ImportJobActionStatus.COMPLETED,
            ImportJobAction.rolled_back_at.is_(None),
            cast(ImportJobAction.payload["library_file_id"].as_string(), String)
            == cast(LibraryFile.id, String),
            ~select(ArchiveMetadataPublication.id)
            .where(ArchiveMetadataPublication.library_file_id == LibraryFile.id)
            .exists(),
        )
        .execution_options(populate_existing=True)
    )
    if file_ids is not None:
        stmt = stmt.where(LibraryFile.id.in_(file_ids))
    receipts: dict[int, Enrichment] = {}
    seen: set[int] = set()
    for row in await session.execute(stmt):
        lid = row.LibraryFile.id
        if lid in seen:
            receipts.pop(lid, None)
        elif receipt := _receipt(row):
            receipts[lid] = receipt
        seen.add(lid)

    legacy = {lid: r for lid, r in receipts.items() if not r.digest}
    if legacy:
        # File IDs are reusable. Bind the completion event to its job, issue and path.
        logs = await session.execute(
            select(ImportJobLog.import_job_id, ImportJobLog.logged_at, ImportJobLog.data).where(
                ImportJobLog.event == "import_file_comicinfo_enrichment_completed",
                ImportJobLog.import_job_id.in_({r.job_id for r in legacy.values()}),
                cast(ImportJobLog.data["library_file_id"].as_string(), String).in_(
                    [str(lid) for lid in legacy]
                ),
            )
        )
        confirmed = set()
        for job_id, logged_at, data in logs:
            if not isinstance(data, dict) or type(data.get("library_file_id")) is not int:
                continue
            r = legacy.get(data["library_file_id"])
            if (
                r
                and r.job_id == job_id
                and data.get("issue_id") == r.issue_id
                and data.get("issue_cv_id") == r.cv_id
                and data.get("destination_path") == r.path
                and abs((logged_at - r.completed).total_seconds()) < 1
            ):
                confirmed.add(r.file_id)
        for lid in legacy.keys() - confirmed:
            del receipts[lid]
    return receipts


async def preserve_rename_digests(session: AsyncSession, files: list[LibraryFile]) -> None:
    """Retain the expected bytes before the old path stops matching the journal."""
    from pullbox.services.file_variants import follow_verified_conversion, placement

    placements = {
        file.id: file
        for file in files
        if file.storage_mode == LibraryFileStorageMode.MANAGED
        and file.issue_id is not None
        and file.file_hash is None
    }
    ids = list(placements)
    for start in range(0, len(ids), 400):
        batch = ids[start : start + 400]
        converted = await conversion_records(session, batch)
        receipts = await enrichment_records(session, batch)
        for file_id in batch:
            file = placements[file_id]
            if conversion := converted.get(file_id):
                previous = placement(file)
                file.file_hash = conversion.digest
                await follow_verified_conversion(session, file, previous)
                continue
            original = _digest(file.source_signature, file.file_path)
            if not original:
                continue
            receipt = receipts.get(file_id)
            # A legacy write without an output checksum still needs review.
            # Never hash a possibly replaced file to establish new ownership.
            if receipt:
                file.file_hash = receipt.digest
            elif file.source_signature["size"] == file.file_size:
                file.file_hash = original


def expected_digest(
    file: LibraryFile, receipt: Enrichment | ConversionReceipt | None
) -> str | None:
    """Prefer the latest verified write, never the bytes a scan just observed."""
    return (
        file.file_hash
        or (receipt.digest if receipt else None)
        or (file.source_signature or {}).get("content_digest")
    )


async def digest_evidence(
    session: AsyncSession, files: Sequence[LibraryFile]
) -> tuple[dict[int, str | None], dict[int, Enrichment]]:
    ids = [f.id for f in files if f.issue_id is not None and not f.file_hash]
    receipts: dict[int, Enrichment] = {}
    outputs: dict[int, ConversionReceipt] = {}
    for start in range(0, len(ids), 400):
        batch = ids[start : start + 400]
        converted = await conversion_records(session, batch)
        outputs.update(converted)
        receipts.update(
            await enrichment_records(session, [fid for fid in batch if fid not in converted])
        )
    digests = {f.id: expected_digest(f, outputs.get(f.id) or receipts.get(f.id)) for f in files}
    return digests, receipts


async def current_digest(session: AsyncSession, file: LibraryFile) -> str | None:
    digests, _ = await digest_evidence(session, [file])
    return digests[file.id]


def verify_legacy_archive(path: Path, receipt: Enrichment) -> bool:
    """After normal size and safety checks, verify root XML timing and all member CRCs."""
    local = receipt.modified.astimezone().replace(tzinfo=None)
    try:
        with ZipFile(path) as archive:
            members = [m for m in archive.infolist() if not m.is_dir()]
            xml = [m for m in members if m.filename.lower() == "comicinfo.xml"]
            if len(xml) != 1 or not 0 <= (local - datetime(*xml[0].date_time)).total_seconds() < 2:
                return False
            if any(m is not xml[0] and m.date_time >= xml[0].date_time for m in members):
                return False
            return archive.testzip() is None
    except (BadZipFile, EOFError, OSError, RuntimeError, ValueError, zlib.error):
        return False
