"""Reinspect explicitly recovered files without relaxing ordinary source guards."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.core.file_safety import (
    get_archive_size_limit_bytes,
    is_dangerous_file_blocking_enabled,
)
from pullbox.core.library_file_ownership import (
    ReferencedFileValidationError,
    build_file_identity_signature,
    validate_file_identity_signature,
)
from pullbox.models.issue import Issue
from pullbox.models.series import Series
from pullbox.services.import_recovery_approvals import source_approval
from pullbox.services.import_recovery_identity import (
    MIXED_IDENTITY_REVIEW_ERROR,
    fresh_mixed_identity_agrees,
)
from pullbox.services.import_review_recheck import (
    _apply_completed_file_recheck,
    _retry_source_roots,
    inspect_review_source,
)
from pullbox.services.import_source_metadata import source_metadata_for_import_file
from pullbox.services.naming_identity import path_conflict

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.import_job import ImportedFile, ImportedSeries, ImportJob


async def refresh_recovery_source(
    session: AsyncSession,
    job: ImportJob,
    item: ImportedSeries,
    file: ImportedFile,
    *,
    resolved_issue_id: int | None = None,
) -> None:
    """Refresh a remounted source only after archive and exact issue checks pass."""
    manual = file.match_method == "orphan_recovery"
    diagnostics = dict(file.diagnostics or {})
    source_metadata = diagnostics.get("source_metadata")
    folder_conflict = isinstance(source_metadata, dict) and bool(
        source_metadata.get("identity_conflicts")
    )
    approval = await asyncio.to_thread(source_approval, file)
    approved_code = approval.code if approval else None
    if (
        not manual
        and approved_code is None
        and dict(item.diagnostics or {}).get("kind")
        not in {
            "known_series_recovery",
            "deferred_recovery",
            "completed_import_mixed_folder_recovery",
        }
    ):
        return
    previous = dict(file.source_signature or {})
    path = Path(file.file_path)
    current = await asyncio.to_thread(build_file_identity_signature, path)
    device_changed = previous.get("device") != current["device"]
    # Only device renumbering is eligible, never a different path, inode,
    # size or timestamp. The global signature validator remains strict.
    expected = {**previous, "device": current["device"]} if device_changed else previous
    validate_file_identity_signature(expected, current)
    if device_changed and not isinstance(previous.get("device"), int):
        raise ReferencedFileValidationError("source_signature_missing", "Missing source identity.")
    if not folder_conflict and not device_changed:
        return

    # A per-file approval is not an issue match. Reprove an execution candidate
    # from the archive itself before accepting even a device-only change.
    use_candidate = (
        device_changed
        and approval is not None
        and file.matched_issue_id is None
        and file.matched_issue_cv_id is None
        and resolved_issue_id is not None
    )
    target_id = resolved_issue_id if use_candidate else file.matched_issue_id
    target = await session.scalar(
        select(Issue)
        .join(Series, Series.id == Issue.series_id)
        .where(
            Issue.id == target_id
            if target_id is not None
            else Issue.comicvine_id == file.matched_issue_cv_id,
            Issue.comicvine_id.is_not(None),
            Series.id == item.series_id,
            Series.comicvine_id == item.cv_id,
        )
    )
    if target is None or target.comicvine_id is None:
        raise ReferencedFileValidationError(
            "source_identity_changed", "The recovery issue does not belong to the reviewed series."
        )
    if reason := await path_conflict(session, path, target.series_id, target.id):
        raise ReferencedFileValidationError("source_identity_changed", reason)
    if file.matched_issue_cv_id not in (None, target.comicvine_id) or (
        use_candidate and file.comicvine_issue_id not in (None, target.comicvine_id)
    ):
        raise ReferencedFileValidationError(
            "source_identity_changed", "Recovery issue IDs disagree."
        )
    roots = await _retry_source_roots(session, job, file_ids=[file.id])
    pairs = [(root, await asyncio.to_thread(root.resolve, strict=True)) for root in roots]
    block_dangerous = await is_dangerous_file_blocking_enabled(session)
    max_size = await get_archive_size_limit_bytes(session)
    if approved_code == "archive_decompressed_size_limit":
        max_size = sys.maxsize
    metadata, content, signature = await asyncio.to_thread(
        inspect_review_source,
        path,
        source_metadata_for_import_file(item, file),
        expected,
        roots=pairs,
        block_dangerous=block_dangerous,
        max_archive_size=max_size,
        accept_replaced_files=False,
        sidecars={},
    )
    content_block = content.get("file_safety")
    if (
        approved_code == "single_page_comic"
        and isinstance(content_block, dict)
        and content_block.get("code") == approved_code
    ):
        content = {key: value for key, value in content.items() if key != "file_safety"}
    embedded = metadata.diagnostics.get("embedded_identity")
    series = await session.get(Series, target.series_id)
    fresh_mixed_match = series is not None and fresh_mixed_identity_agrees(
        file, metadata, target, series
    )
    if (
        "file_safety" not in content
        and (not isinstance(embedded, dict) or embedded.get("issue_id") != target.comicvine_id)
        and (use_candidate or not fresh_mixed_match)
    ):
        raise ReferencedFileValidationError(
            "source_identity_changed",
            MIXED_IDENTITY_REVIEW_ERROR,
        )
    ready = _apply_completed_file_recheck(
        file,
        metadata,
        content,
        signature,
        reviewed_series_cv_id=item.cv_id,
    )
    if not ready:
        block = file.diagnostics["source_revalidation"]
        raise ReferencedFileValidationError(str(block["code"]), str(block["reason"]))
    file.diagnostics = {
        **file.diagnostics,
        "source_recheck": {
            **file.diagnostics["source_recheck"],
            "reason": "device_renumbered" if device_changed else "reviewed_issue_assignment",
            "previous_signature": previous,
        },
    }
