"""Import all verified wanted files of one client job without resubmitting it."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.core.library_file_ownership import build_managed_placement_signature
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.issue import Issue
from pullbox.services.catalog_count_sync import record_pack_output
from pullbox.services.direct_artifact_pack import DirectArtifactPackError
from pullbox.services.direct_pack_paired_metadata import stage_pack_metadata
from pullbox.services.direct_paired_metadata import DirectMetadataReviewError
from pullbox.services.download_identity import verify_comic
from pullbox.services.issue_import_service import (
    execute_manual_issue_import,
    prepare_manual_issue_import,
)
from pullbox.services.managed_comicinfo_review import ManagedComicInfoReview
from pullbox.tasks.download_discovery import select_members
from pullbox.tasks.download_post_processing_sources import DiscoveryReviewError, comic_files

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.tasks.download_post_processing_source_validation import SourceValidationResult


async def import_client_pack(
    session: AsyncSession,
    download: DownloadHistory,
    source: SourceValidationResult,
    *,
    paired: bool,
) -> Path:
    from pullbox.core.file_safety import get_allowed_extensions

    claim = download.post_processing_claim_token
    original = (
        download.issue_id,
        download.title,
        download.downloaded_path,
        download.download_client_config_id,
    )
    prepared = [
        await prepare_manual_issue_import(
            session, issue_id=issue_id, file_path=str(path), move_to_library=True
        )
        for issue_id, path in source.members
    ]
    changed = "The job, files or wanted issues changed. Recheck the retained files before retrying."
    if any(item.issue.library_file is not None for item in prepared):
        raise DiscoveryReviewError(changed)
    proofs = {
        item.issue_id: await verify_comic(session, item.issue, item.source_path)
        for item in prepared
    }

    async def check_claim() -> None:
        if not await session.scalar(
            select(DownloadHistory.id).where(
                DownloadHistory.id == download.id,
                DownloadHistory.post_processing_claim_token == claim,
                DownloadHistory.state == DownloadState.COMPLETED,
                DownloadHistory.imported_at.is_(None),
            )
        ):
            raise DiscoveryReviewError(changed)

    async def lock_owner() -> None:
        await session.refresh(download, with_for_update=True)
        await check_claim()
        if original != (
            download.issue_id,
            download.title,
            download.downloaded_path,
            download.download_client_config_id,
        ):
            raise DiscoveryReviewError(changed)
        await session.execute(
            select(Issue.id)
            .where(Issue.id.in_([p.issue_id for p in prepared]))
            .order_by(Issue.id)
            .with_for_update()
        )
        files = await asyncio.to_thread(
            comic_files, source.probe_root, await get_allowed_extensions(session)
        )
        if await select_members(session, download, files) != source.members:
            raise DiscoveryReviewError(changed)
        for item in prepared:
            await session.refresh(item.issue, ["library_file"])
            if item.issue.library_file is not None:
                raise DiscoveryReviewError(changed)

    # Paired outputs use the same verified staging and rollback as direct packs.
    # Non-paired jobs also copy, so an incomplete batch never consumes its inputs.
    copies: list[tuple[Path, dict[str, int | str]]] = []
    try:
        async with AsyncExitStack() as stack:
            staged = {}
            if paired:
                staged = await stack.enter_async_context(
                    stage_pack_metadata(
                        session,
                        prepared,
                        source_pack=None,
                        lock_owner=lock_owner,
                        allow_resource_safety_exception=False,
                        cancellation_check=check_claim,
                    )
                )
                if len(staged) != len(prepared):
                    raise DiscoveryReviewError(changed)
            else:
                await lock_owner()
            paths = {}
            for item in prepared:
                member = staged.get(item.issue_id)
                review = ManagedComicInfoReview()
                result = await execute_manual_issue_import(
                    session,
                    item,
                    operator_selected_file=False,
                    use_paired_metadata=False,
                    staged_pack_member=member,
                    client_pack_member=True,
                    download_proof=proofs[item.issue_id],
                    preserve_source=True,
                    legacy_materializer=review.materialize if not paired else None,
                    cancellation_check=check_claim,
                )
                file = result.library_file
                path = Path(file.file_path)
                paths[item.issue_id] = path
                if member is None:
                    copies.append(
                        (path, await asyncio.to_thread(build_managed_placement_signature, path))
                    )
                    review.record(file)
                else:
                    record_pack_output(file, member.output_signature, member.plan.metadata)
            await check_claim()
            await session.flush()
            return paths[download.issue_id]
    except (DirectArtifactPackError, DirectMetadataReviewError) as exc:
        raise DiscoveryReviewError(str(exc)) from exc
    except BaseException:
        for path, signature in copies:
            if (
                path.is_file()
                and await asyncio.to_thread(build_managed_placement_signature, path) == signature
            ):
                await asyncio.to_thread(path.unlink)
        raise
