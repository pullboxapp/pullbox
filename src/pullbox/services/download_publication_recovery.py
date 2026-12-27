"""Finish a failed download whose exact paired output is already in the library."""

import hashlib
import os
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from threading import Event
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pullbox.models import Issue, LibraryFile
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication, PublicationState
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.issue import IssueStatus
from pullbox.services.archive_metadata_binding import (
    ArchiveMetadataBinding,
    ArchiveMetadataTarget,
    _inspect_target,
    read_archive_metadata_binding,
    require_unowned_metadata_file,
    revalidate_archive_metadata_target,
)
from pullbox.services.archive_metadata_finalization import record_verified_archive_file
from pullbox.services.archive_metadata_publication import (
    ArchivePublicationError,
    ArchivePublicationPlan,
    _clean_session,
    _digest,
    _file_work,
    _lock_binding,
    _locked_row,
    _receipt,
    load_archive_publication,
)
from pullbox.services.library_conversion_recovery import require_no_library_conversion
from pullbox.services.library_mutation_coordination import lock_file_mutation_admission
from pullbox.services.library_removal import require_no_library_removal
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.post_processing_operation_progress import (
    project_post_processing_operation_progress,
)
from pullbox.services.post_processing_recovery import finish_file_review, matches_registration

_HELD = (PublicationState.REVIEW, PublicationState.PUBLISHED)


def _failed(download: DownloadHistory) -> bool:
    return (
        download.download_client != DownloadClientType.DIRECT
        and download.state == DownloadState.FAILED
        and download.completed_at is not None
        and download.imported_at is None
        and download.error_message != "Cancelled by user"
        and bool(download.downloaded_path and download.final_path)
        and download.post_processing_claim_token is None
        and download.post_processing_claimed_at is None
    )


async def pending_download_publications(
    session: AsyncSession, history: Sequence[DownloadHistory]
) -> set[int]:
    """Identify the failed handoff by its operation, not error text or issue number."""
    operations = {
        str(uuid5(NAMESPACE_URL, f"pullbox:download-metadata:{item.id}")): item.id
        for item in history
        if _failed(item)
    }
    if not operations:
        return set()
    rows = await session.scalars(
        select(ArchiveMetadataPublication.operation_id).where(
            ArchiveMetadataPublication.operation_id.in_(operations),
            ArchiveMetadataPublication.state.in_(_HELD),
        )
    )
    return {operations[operation] for operation in rows}


def _verify_owner(plan: ArchivePublicationPlan, current: ArchiveMetadataBinding) -> None:
    old = plan.target.binding
    series, issue = current.metadata.series, current.metadata.issues[0]
    if (
        plan.import_owner is not None
        or plan.metadata_job_id is not None
        or plan.propagation_fields is not None
        or replace(current, metadata=old.metadata) != old
        or len(old.metadata.issues) != 1
        or old.metadata.series.local_id != series.local_id
        or old.metadata.issues[0].local_id != issue.local_id
        or not plan.series.identities
        or not plan.issue.identities
        or not set(plan.series.identities) <= set(series.identities)
        or not set(plan.issue.identities) <= set(issue.identities)
        or plan.issue.values.issue_number_text != issue.values.issue_number_text
    ):
        raise ArchivePublicationError("binding_changed")


def _recheck(target: ArchiveMetadataTarget) -> None:
    target.check_unchanged()
    if target.path.lstat().st_nlink != 1:
        raise ArchivePublicationError("file_changed")


def _inspect_output(
    plan: ArchivePublicationPlan, binding: ArchiveMetadataBinding, stop: Event
) -> ArchiveMetadataTarget:
    # A remount may renumber inodes. Only this read-only completion can rebind
    # them, using the exact published content, not the old pre-write file size.
    path = plan.target.path
    if str(path) != binding.file_path or path.resolve(strict=True) != path:
        raise ArchivePublicationError("unsafe_path")
    expected = plan.stage_fingerprint
    observed = replace(
        binding,
        file_size=expected[2],
        file_modified_at=datetime.fromtimestamp(path.lstat().st_mtime, UTC),
    )
    target = _inspect_target(observed)
    if (
        target.path != path
        or target.fingerprint[3] != expected[3]
        or target.fingerprint[5] != expected[5]
        or [d[0] for d in target.directories] != [d[0] for d in plan.target.directories]
        or path.lstat().st_nlink != 1
        or _digest(path, target.fingerprint, stop) != plan.output_digest
    ):
        raise ArchivePublicationError("file_changed")
    _recheck(target)
    return target


async def finish_download_publication(session: AsyncSession, download_id: int) -> None:
    """Verify outside locks, then settle file and history in one caller-owned transaction."""
    _clean_session(session)
    operation = uuid5(NAMESPACE_URL, f"pullbox:download-metadata:{download_id}")
    async with async_sessionmaker(session.bind, expire_on_commit=False)() as reader:
        original = await reader.get(DownloadHistory, download_id)
        receipt = await load_archive_publication(reader, operation)
        if not original or not _failed(original) or not receipt or receipt.state not in _HELD:
            raise ArchivePublicationError("publication_changed")
        plan = receipt.plan
        file_id = plan.target.binding.library_file_id
        binding = await read_archive_metadata_binding(
            reader, file_id, expected_issue_id=original.issue_id
        )
        _verify_owner(plan, binding)
        if original.final_path != binding.file_path:
            raise ArchivePublicationError("binding_changed")

    target = await _file_work(lambda stop: _inspect_output(plan, binding, stop))
    async with metadata_write_scope(session):
        await lock_file_mutation_admission(session)
        await _lock_binding(session, plan)
        row = await _locked_row(session, operation)
        download = await session.get(
            DownloadHistory, download_id, with_for_update=True, populate_existing=True
        )
        if (
            not download
            or not _failed(download)
            or download.issue_id != original.issue_id
            or download.download_client != original.download_client
            or download.final_path != original.final_path
            or download.updated_at != original.updated_at
            or download.created_at > row.created_at
            or _receipt(row) != receipt
            or row.active_file_id != file_id
            or row.library_file_id != file_id
            or row.active_path_key != hashlib.sha256(os.fsencode(target.path)).hexdigest()
        ):
            raise ArchivePublicationError("publication_changed")
        await require_no_library_conversion(session, target.path, include_descendants=False)
        await require_no_library_removal(session, target.path, include_descendants=False)
        await require_unowned_metadata_file(session, file_id)
        await revalidate_archive_metadata_target(session, replace(target, binding=binding))
        issue = await session.get(Issue, download.issue_id, populate_existing=True)
        file = await session.get(LibraryFile, file_id)
        if (
            issue is None
            or issue.status != IssueStatus.OWNED
            or file is None
            or not matches_registration(download, file)
            or file.file_hash not in (None, plan.source_digest, plan.output_digest)
        ):
            raise ArchivePublicationError("binding_changed")
        await _file_work(lambda _: _recheck(target))
        await record_verified_archive_file(session, receipt, target.binding.file_modified_at)
        download.state = DownloadState.COMPLETED
        download.imported_at = datetime.now(UTC)
        download.error_message = None
        download.post_processing_size_approval = None
        await finish_file_review(session, download)
        await project_post_processing_operation_progress(
            session,
            download,
            SimpleNamespace(phase="import_complete", phase_label="Import complete"),
        )
        row.state = PublicationState.FINALIZED
        row.revision += 1
        row.active_file_id = None
        row.active_path_key = None
        await session.flush()
        await _file_work(lambda _: _recheck(target))
