"""Approve one retained ZIP comic for one completed-download processing attempt."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING

from sqlalchemy import update

from pullbox.core.archive import ArchiveError, ArchiveReader
from pullbox.core.archive_metadata import MAX_METADATA_BYTES
from pullbox.core.exceptions import ConfigurationError
from pullbox.core.file_safety import (
    FileSafetyError,
    get_archive_size_limit_bytes,
    run_safety_checks,
)
from pullbox.core.library_file_ownership import (
    build_file_identity_signature,
    build_managed_placement_signature,
)
from pullbox.models.download import DownloadHistory, DownloadState

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession

_SIZE_FAILURE = re.compile(
    r"File safety: Archive decompressed size \(([0-9][0-9,]{0,24}) bytes\) "
    r"exceeds limit \(([0-9][0-9,]{0,24}) bytes\)"
)


class PostProcessingSizeApprovalError(ValueError):
    """The saved failure or current archive cannot authorize an exception."""


def size_approval_details(download: DownloadHistory) -> tuple[int, int] | None:
    """A legacy failure can offer review, but is not itself approval evidence."""
    from pullbox.services.post_processing_recovery import retry_candidate

    raw_path = download.downloaded_path
    if (
        not retry_candidate(download)
        or download.final_path is not None
        or not raw_path
        or PureWindowsPath(raw_path).suffix.lower() not in {".cbz", ".zip"}
    ):
        return None
    match = _SIZE_FAILURE.fullmatch(download.error_message or "")
    if match is None:
        return None
    measured, limit = (int(value.replace(",", "")) for value in match.groups())
    return (measured, limit) if 0 < limit < measured < 2**63 else None


def _identity(path: Path) -> dict[str, int | str]:
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise PostProcessingSizeApprovalError(
            "The exact downloaded archive is missing, unreadable, or is a link. "
            "Check the download path before retrying. No new download was started."
        )
    try:
        return {**build_file_identity_signature(path), "ctime_ns": path.stat().st_ctime_ns}
    except (OSError, ConfigurationError) as exc:
        raise PostProcessingSizeApprovalError(
            "The downloaded archive could not be identified."
        ) from exc


def require_approved_archive_identity(path: Path, approval: dict[str, object]) -> None:
    if _identity(path) != approval.get("source_signature"):
        raise PostProcessingSizeApprovalError(
            "The downloaded archive changed after approval. No files were imported."
        )


def _expanded_bytes(approval: dict[str, object]) -> int:
    value = approval.get("expanded_bytes")
    if type(value) is not int or not 0 < value < 2**63:
        raise PostProcessingSizeApprovalError("The saved size approval is invalid.")
    return value


def recheck_approved_archive(path: Path, approval: dict[str, object]) -> None:
    """Re-run all safety checks, raising only the ceiling for the exact verified file."""
    expanded = _expanded_bytes(approval)
    require_approved_archive_identity(path, approval)
    try:
        report = run_safety_checks(path, block_dangerous=True, max_archive_size=expanded)
        if len(report.archives) != 1 or report.archives[0].total_size != expanded:
            raise PostProcessingSizeApprovalError(
                "The current archive does not match the recorded expanded size. "
                "Retry processing to recheck it."
            )
        if any(member.is_link for member in ArchiveReader(path).list_members()):
            raise PostProcessingSizeApprovalError("An archive containing links cannot be approved.")
    except (FileSafetyError, ArchiveError, OSError) as exc:
        raise PostProcessingSizeApprovalError(
            "The archive could not pass its other file safety checks. No new download was started."
        ) from exc
    require_approved_archive_identity(path, approval)


def _content_digest(path: Path) -> str:
    try:
        digest = build_managed_placement_signature(path)["content_digest"]
    except (OSError, ConfigurationError) as exc:
        raise PostProcessingSizeApprovalError("The archive content could not be verified.") from exc
    assert isinstance(digest, str)
    return digest


def approved_metadata_budget(path: Path, approval: dict[str, object]) -> int:
    """Extend the budget to the identical managed copy, plus the bounded XML overhead."""
    before = _identity(path)
    if _content_digest(path) != approval.get("content_digest") or _identity(path) != before:
        raise PostProcessingSizeApprovalError(
            "The managed copy does not match the approved download."
        )
    return _expanded_bytes(approval) + 2 * MAX_METADATA_BYTES


def build_archive_size_approval(path: Path, expanded: int) -> dict[str, object]:
    approval: dict[str, object] = {"expanded_bytes": expanded, "source_signature": _identity(path)}
    recheck_approved_archive(path, approval)
    approval["content_digest"] = _content_digest(path)
    require_approved_archive_identity(path, approval)
    return approval


async def queue_approved_post_processing(
    session: AsyncSession,
    download: DownloadHistory,
    *,
    expected: dict[str, object] | None = None,
    before_queue: Callable[[], Awaitable[None]] | None = None,
) -> int:
    """Validate before taking the writer lock; a stale or duplicate click cannot requeue."""
    from pullbox.tasks.download_post_processing_sources import _resolve_local_path

    details = size_approval_details(download)
    if details is None:
        raise PostProcessingSizeApprovalError(
            "This processing failure does not allow a size exception."
        )
    expanded, recorded_limit = details
    if await get_archive_size_limit_bytes(session) != recorded_limit:
        raise PostProcessingSizeApprovalError(
            "The archive limit changed. Use Retry processing to recheck it."
        )
    download_id, raw_path, failure = download.id, download.downloaded_path, download.error_message
    client_id = download.download_client_config_id
    try:
        resolved = await _resolve_local_path(session, download)
    except (OSError, ValueError) as exc:
        raise PostProcessingSizeApprovalError(
            "Check the completed download path mapping before approving."
        ) from exc
    if not resolved:
        raise PostProcessingSizeApprovalError("The completed download path could not be resolved.")
    await session.rollback()
    approval = await asyncio.to_thread(build_archive_size_approval, Path(resolved), expanded)
    if expected is not None and expected != approval:
        raise PostProcessingSizeApprovalError("The approved archive changed. Preview again.")
    if before_queue:
        await before_queue()
    from pullbox.services.post_processing_recovery import dismissed_recovery

    result = await session.execute(
        update(DownloadHistory)
        .where(
            DownloadHistory.id == download_id,
            DownloadHistory.state == DownloadState.FAILED,
            DownloadHistory.downloaded_path == raw_path,
            DownloadHistory.error_message == failure,
            DownloadHistory.download_client_config_id == client_id,
            DownloadHistory.imported_at.is_(None),
            DownloadHistory.final_path.is_(None),
            DownloadHistory.post_processing_claim_token.is_(None),
            DownloadHistory.post_processing_claimed_at.is_(None),
            ~dismissed_recovery(session),
        )
        .values(
            state=DownloadState.COMPLETED,
            post_processing_size_approval=approval,
            post_processing_claim_token=None,
            post_processing_claimed_at=None,
        )
        .returning(DownloadHistory.id)
    )
    if result.scalar_one_or_none() is None:
        raise PostProcessingSizeApprovalError(
            "The download changed or was already queued. Reload History."
        )
    return download_id
