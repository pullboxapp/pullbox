"""Review one already-placed download without re-entering acquisition or placement."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import update

from pullbox.core.file_safety import (
    FileSafetyError,
    get_archive_size_limit_bytes,
    inspect_zip_archive_safety,
)
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.schemas.issue_file_metadata import DownloadMetadataApproval, DownloadMetadataPreview
from pullbox.services.download_publication_recovery import pending_download_publications
from pullbox.services.issue_file_metadata import prepare_acquired_metadata
from pullbox.services.post_processing_recovery import (
    dismissed_recovery,
    retry_candidate,
    retry_target_changed,
)
from pullbox.services.post_processing_size_approval import (
    PostProcessingSizeApprovalError,
    approved_metadata_budget,
    build_archive_size_approval,
    require_approved_archive_identity,
)
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.schemas.issue_file_metadata import FileMetadataChoices

DOWNLOAD_METADATA_CONFLICT = "The download's embedded metadata disagrees with its library metadata."


def has_download_metadata_review(download: DownloadHistory) -> bool:
    """Identify a candidate without scanning archives on every History poll.

    Callers must also check the retained registration and pending publication.
    """
    return bool(
        retry_candidate(download)
        and download.final_path
        and download.final_path.casefold().endswith(".cbz")
    )


def saved_download_metadata_review(download: DownloadHistory) -> DownloadMetadataApproval | None:
    row = download.post_processing_size_approval or {}
    review = row.get("metadata_review")
    return DownloadMetadataApproval.model_validate(review) if review is not None else None


def _expanded_size(path: Path) -> int:
    try:
        report = inspect_zip_archive_safety(path, block_dangerous=True)
    except FileSafetyError as exc:
        raise PostProcessingSizeApprovalError("The library copy could not be inspected.") from exc
    if (
        report is None
        or report.traversal_entries
        or report.dangerous_entries
        or not 0 < report.total_size < 2**63
    ):
        raise PostProcessingSizeApprovalError("This library copy did not pass its archive checks.")
    return report.total_size


async def preview_download_metadata(
    session: AsyncSession, download: DownloadHistory, choices: FileMetadataChoices
) -> DownloadMetadataPreview:
    if not has_download_metadata_review(download):
        raise PostProcessingSizeApprovalError(
            "This download has no library copy awaiting metadata review."
        )
    path = download.final_path
    if await retry_target_changed(session, download):
        raise PostProcessingSizeApprovalError(
            "The library copy no longer belongs to this download. No files were changed."
        )
    if await pending_download_publications(session, [download]):
        raise PostProcessingSizeApprovalError(
            "Choose Finish recovery in Post-processing History to verify the saved copy first."
        )
    limit = await get_archive_size_limit_bytes(session)
    prepared = await prepare_acquired_metadata(
        session, download.issue_id, limit=limit, choices=choices
    )
    if prepared.preview.converts_to_cbz or prepared.target.binding.file_path != path:
        raise PostProcessingSizeApprovalError(
            "The registered download copy changed. No files were changed."
        )
    expanded = await asyncio.to_thread(_expanded_size, prepared.target.path)
    await asyncio.to_thread(prepared.target.check_unchanged)
    return DownloadMetadataPreview(
        **prepared.preview.model_dump(), expanded_bytes=expanded, limit_bytes=limit
    )


def _check_retained_pair(source: Path, target: Path, expanded: int) -> dict[str, object]:
    # Both paths must be distinct files: never replace an alias to the original.
    if source.samefile(target):
        raise PostProcessingSizeApprovalError("The library copy is not separate from the original.")
    approval = build_archive_size_approval(source, expanded)
    approved_metadata_budget(target, approval)
    require_approved_archive_identity(source, approval)
    return approval


async def queue_download_metadata_review(
    session: AsyncSession,
    download: DownloadHistory,
    body: DownloadMetadataApproval,
    *,
    before_queue: Callable[[], Awaitable[None]] | None = None,
) -> None:
    from pullbox.tasks.download_post_processing_sources import _resolve_local_path

    preview = await preview_download_metadata(session, download, body.choices)
    if not preview.ready:
        raise PostProcessingSizeApprovalError(
            "Resolve the metadata conflicts and update the preview first."
        )
    if (body.review_key, body.expanded_bytes, body.limit_bytes) != (
        preview.review_key,
        preview.expanded_bytes,
        preview.limit_bytes,
    ):
        raise PostProcessingSizeApprovalError(
            "The file, metadata, or size limit changed. Preview again."
        )
    target = download.final_path
    assert target is not None
    download_id, issue_id = download.id, download.issue_id
    raw, error = download.downloaded_path, download.error_message
    plan: dict[str, object] = {}
    if preview.expanded_bytes > preview.limit_bytes:
        try:
            source = await _resolve_local_path(session, download)
            await session.rollback()
            if not source:
                raise PostProcessingSizeApprovalError(
                    "The retained download path could not be resolved."
                )
            plan = await asyncio.to_thread(
                _check_retained_pair, Path(source), Path(target), preview.expanded_bytes
            )
        except OSError as exc:
            raise PostProcessingSizeApprovalError(
                "The retained download or library copy is missing or unreadable. "
                "No files were changed."
            ) from exc
    plan["metadata_review"] = body.model_dump(mode="json")
    plan["library_file_id"] = preview.file_id
    if before_queue:
        await before_queue()
    await ensure_no_active_import_file_mutation(session)
    result = await session.execute(
        update(DownloadHistory)
        .where(
            DownloadHistory.id == download_id,
            DownloadHistory.issue_id == issue_id,
            DownloadHistory.state == DownloadState.FAILED,
            DownloadHistory.imported_at.is_(None),
            DownloadHistory.final_path == target,
            DownloadHistory.downloaded_path == raw,
            DownloadHistory.error_message == error,
            DownloadHistory.post_processing_claim_token.is_(None),
            DownloadHistory.post_processing_claimed_at.is_(None),
            ~dismissed_recovery(session),
        )
        .values(
            state=DownloadState.COMPLETED,
            post_processing_size_approval=plan,
            post_processing_claimed_at=None,
        )
        .returning(DownloadHistory.id)
    )
    if result.scalar_one_or_none() is None:
        raise PostProcessingSizeApprovalError(
            "The download changed or was already queued. Reload History."
        )
