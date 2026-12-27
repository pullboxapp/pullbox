"""Separate legacy transfers with independent proof from operator-trusted copies."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import select
from sqlalchemy.orm import aliased

from pullbox.core.acquisition import AcquisitionProtocol
from pullbox.models.airdcpp import AirDcppAcquisition
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.import_job import ImportedFile
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, LibraryRoot
from pullbox.models.library_conversion import LibraryConversion
from pullbox.models.series import Series
from pullbox.services.post_processing_recovery import matches_registration
from pullbox.utilities.executors.integrity_checks import check_file_integrity

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger()


@dataclass(frozen=True)
class BaselineReceipt:
    file_id: int
    series_id: int
    issue_id: int
    root_id: int
    path: str
    size: int
    pages: int
    mtime_ns: int
    evidence: str
    download_id: int | None
    tth: str | None


def _receipt(
    file: LibraryFile,
    series_id: int,
    download: DownloadHistory | None,
    transfer: AirDcppAcquisition | None,
) -> BaselineReceipt | None:
    sig, snapshot = file.source_signature, file.naming_snapshot
    if not isinstance(sig, dict) or not isinstance(snapshot, dict):
        return None
    modified = sig.get("mtime_ns")
    # A remount or a folder rename can change the inode or ancestor, not the
    # original filename, registration, length or modification time.
    if (
        file.issue_id is None
        or file.library_root_id is None
        or not file.page_count
        or file.page_count < 2
        or sig.get("schema_version") != 1
        or "content_digest" in sig
        or "content_digest_algorithm" in sig
        or not isinstance(modified, int)
        or sig.get("size") != file.file_size
        or file.file_name != Path(file.file_path).name
        or Path(str(sig.get("resolved_path"))).name != file.file_name
        or snapshot.get("target_file_name") != file.file_name
        or not isinstance(snapshot.get("issue"), dict)
        or not isinstance(snapshot.get("series"), dict)
        or snapshot["issue"].get("id") != file.issue_id
        or snapshot["series"].get("id") != series_id
    ):
        return None
    try:
        # Match stat.st_mtime without first rounding the full nanosecond integer.
        seconds, fraction = divmod(modified, 1_000_000_000)
        if datetime.fromtimestamp(seconds + fraction / 1e9, UTC) != file.file_modified_at:
            return None
    except (ValueError, OverflowError, OSError):
        return None
    if download is not None and (
        transfer is None
        or download.protocol != AcquisitionProtocol.DC
        or download.state
        not in (DownloadState.FAILED, DownloadState.IMPORTED, DownloadState.COMPLETED)
        or download.replace_existing_file
        or not matches_registration(download, file)
        or download.file_size != file.file_size
        or transfer.size_bytes != file.file_size
        or transfer.original_name != download.title
        or transfer.client_state != "completed"
        or not re.fullmatch("[A-Z2-7]{39}", transfer.tth)
    ):
        return None
    evidence = json.dumps(
        [sig, snapshot, file.created_at, file.file_format], sort_keys=True, default=str
    )
    return BaselineReceipt(
        file.id,
        series_id,
        file.issue_id,
        file.library_root_id,
        file.file_path,
        file.file_size,
        file.page_count,
        modified,
        hashlib.sha256(evidence.encode()).hexdigest(),
        download.id if download else None,
        transfer.tth if transfer else None,
    )


async def baseline_records(
    session: AsyncSession, file_ids: list[int] | None, *, manual: bool
) -> dict[int, BaselineReceipt]:
    if file_ids == []:
        return {}
    other = aliased(LibraryFile)
    stmt = (
        select(LibraryFile, Issue.series_id, DownloadHistory, AirDcppAcquisition)
        .select_from(LibraryFile)
        .join(Issue, Issue.id == LibraryFile.issue_id)
        .join(Series, Series.id == Issue.series_id)
        .join(LibraryRoot, LibraryRoot.id == LibraryFile.library_root_id)
        .outerjoin(
            DownloadHistory,
            (DownloadHistory.final_path == LibraryFile.file_path)
            & (DownloadHistory.download_client == DownloadClientType.AIRDCPP),
        )
        .outerjoin(AirDcppAcquisition, AirDcppAcquisition.download_history_id == DownloadHistory.id)
        .where(
            LibraryFile.file_hash.is_(None),
            LibraryFile.storage_mode == LibraryFileStorageMode.MANAGED,
            Issue.status == IssueStatus.OWNED,
            Series.library_root_id == LibraryRoot.id,
            LibraryRoot.enabled.is_(True),
            LibraryRoot.allow_managed_writes.is_(True),
            DownloadHistory.id.is_(None) if manual else DownloadHistory.id.is_not(None),
            ~select(other.id)
            .where(other.issue_id == LibraryFile.issue_id, other.id != LibraryFile.id)
            .exists(),
            *(
                ~select(model.id).where(model.library_file_id == LibraryFile.id).exists()
                for model in (ArchiveMetadataPublication, LibraryConversion, ImportedFile)
            ),
        )
        .execution_options(populate_existing=True)
    )
    if file_ids is not None:
        stmt = stmt.where(LibraryFile.id.in_(file_ids))
    records: dict[int, BaselineReceipt] = {}
    seen: set[int] = set()
    for file, series_id, download, transfer in await session.execute(stmt):
        if file.id in seen:
            records.pop(file.id, None)
        elif receipt := _receipt(file, series_id, download, transfer):
            records[file.id] = receipt
        seen.add(file.id)
    return records


def transfer_hashes(path: Path) -> tuple[str, str] | None:
    """AirDC++ records a Tiger Tree Hash, not a plain Tiger digest."""
    binary = shutil.which("rhash")
    if not binary or not path.is_absolute():
        return None
    try:
        result = subprocess.run(
            [binary, "--printf=%{tth} %{sha-256}", str(path)],
            capture_output=True,
            check=True,
            timeout=120,
        )
        tth, digest = result.stdout.decode("ascii").split()
        return tth.upper(), digest
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


async def checked_digest(receipt: BaselineReceipt) -> str | None:
    path = Path(receipt.path)
    result = await check_file_integrity(path, deep=True)
    if result.status != "healthy" or result.page_count != receipt.pages or not result.file_hash:
        return None
    if receipt.tth:
        hashes = await asyncio.to_thread(transfer_hashes, path)
        if hashes != (receipt.tth, result.file_hash):
            logger.warning(
                "airdcpp_checksum_unverified",
                file_id=receipt.file_id,
                download_id=receipt.download_id,
                reason="mismatch" if hashes else "unavailable",
            )
            return None
    return result.file_hash
