"""Database application of proven, read-only series rescan matches."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select, update

from pullbox.core.archive import inspect_archive_page_count
from pullbox.core.archive_format import archive_format
from pullbox.core.archive_metadata import original_documents
from pullbox.core.exceptions import ConfigurationError, ValidationError
from pullbox.core.file_ops import register_library_file
from pullbox.core.import_file_edition import saved_publication
from pullbox.core.library_file_ownership import build_file_identity_signature
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import (
    FileFormat,
    LibraryFile,
    LibraryFileStorageMode,
    LibraryRoot,
    MatchConfidence,
)
from pullbox.models.series import Series
from pullbox.services.import_editions import edition_observations
from pullbox.services.import_placement_edition import (
    resolve_publication,
    target_facts,
)
from pullbox.services.library_mutation_coordination import lock_file_mutation_admission
from pullbox.services.manual_import_identity import ManualIssueIdentityConflictError
from pullbox.services.registered_binding import still_verified
from pullbox.services.rescan_checksums import current_digest
from pullbox.services.rescan_ownership import (
    can_manage,
    content_proof,
    governing_root,
    missing,
    policy,
)
from pullbox.services.rescan_size import validate_size_use
from pullbox.services.series_rescan_identity import claims_still_valid
from pullbox.utilities.import_guards import active_import_file_mutation_job_id


async def apply_rescan_match(
    session: Any,
    series_id: int,
    item: dict[str, Any],
    *,
    remember_size: bool = False,
    verify_registration: Callable[[], Awaitable[None]] | None = None,
) -> tuple[str, str]:
    """Recheck ownership immediately before registering a proven local file."""
    if item["outcome"] != "register":
        return "review", item["reason"]
    path = Path(item["file_path"])
    relocating = "moved_from" in item
    manage = "managed_digest" in item
    proof = None
    originals = None
    try:
        file_format = FileFormat(await asyncio.to_thread(archive_format, path))
        page_count = await asyncio.to_thread(inspect_archive_page_count, path)
        signature = await asyncio.to_thread(build_file_identity_signature, path)
        # Use the same microsecond rounding as the paired XML writer.
        stat = await asyncio.to_thread(path.stat)
        if manage or relocating:
            proof = await asyncio.to_thread(content_proof, path, signature)
            if proof["content_digest"] != item.get("managed_digest", item.get("registered_digest")):
                return "review", "The file checksum changed during inspection. Rescan again."
            if manage and not relocating:
                originals = await asyncio.to_thread(original_documents, path)
    except (OSError, ConfigurationError, ValueError):
        return (
            "review",
            "File is unavailable. Check the mount and rescan; ownership was not changed.",
        )
    if signature != item["signature"] or stat.st_mtime_ns != signature["mtime_ns"]:
        return "review", "File changed after inspection. Wait for copying to finish, then rescan."
    with session.no_autoflush:
        existing = list(
            (
                await session.scalars(
                    select(LibraryFile).where(LibraryFile.issue_id == item["issue_id"])
                )
            ).all()
        )
        existing_snapshot = [(record.id, record.file_path) for record in existing]
        for record in existing:
            if record.file_path == str(path):
                continue
            try:
                await asyncio.to_thread(Path(record.file_path).stat)
            except FileNotFoundError:
                continue
            except OSError:
                return (
                    "review",
                    "Existing copy is unreadable. Check the mount; no replacement was made.",
                )
            return "review", "An existing copy is already registered. No file was replaced."
        if len(existing) > 1:
            return (
                "review",
                "Multiple registrations already exist for this issue. Review them before retrying.",
            )
        # Serialize the final ownership checks with other database writers, without
        # holding that write lock during archive inspection or hashing.
        if "size_check" in item or manage or relocating or verify_registration is not None:
            await lock_file_mutation_admission(session)
        await session.execute(
            update(Issue).where(Issue.id == item["issue_id"]).values(status=Issue.status)
        )
        issue = await session.get(Issue, item["issue_id"], populate_existing=True)
        if issue is None or issue.series_id != series_id:
            return "review", "The catalog issue changed or was removed. Rescan again."
        if verify_registration is not None:
            await verify_registration()
        if (
            issue.issue_number_text != item["target_number"]
            or issue.comicvine_id != item["target_cv_id"]
        ):
            return "review", "The catalog identity changed during inspection. Rescan again."
        try:
            if not await claims_still_valid(session, issue, item):
                return "review", "A verified provider link changed during inspection. Rescan again."
        except ManualIssueIdentityConflictError as exc:
            return "review", exc.detail
        if await active_import_file_mutation_job_id(session) is not None:
            return "review", "An import is active. Wait for it to finish, then rescan."
        busy = await session.scalar(
            select(DownloadHistory.id)
            .where(
                DownloadHistory.issue_id == issue.id,
                DownloadHistory.state.not_in([DownloadState.FAILED, DownloadState.IMPORTED]),
                DownloadHistory.imported_at.is_(None),
            )
            .limit(1)
        )
        if busy is not None or issue.status == IssueStatus.DOWNLOADING:
            return (
                "review",
                "This issue has an active download or post-processing task. "
                "Rescan after it finishes.",
            )
        roots = list(
            await session.scalars(select(LibraryRoot).execution_options(populate_existing=True))
        )
        try:
            scope = await asyncio.to_thread(governing_root, path, [policy(root) for root in roots])
        except (OSError, RuntimeError, ValueError):
            return "review", "Check the library root and its permissions before rescanning."
        if scope["id"] != item["root_id"]:
            return "review", "The library root moved during inspection. Rescan again."
        root = next(root for root in roots if root.id == item["root_id"])
        if manage:
            series = await session.get(Series, series_id, populate_existing=True)
            if (
                not series
                or not series.path
                or series.path != item["managed_folder"]
                or not await asyncio.to_thread(
                    can_manage, path, series.path, series.library_root_id, scope
                )
            ):
                return "review", "The managed folder or its permissions changed. Rescan again."
        path_record = await session.scalar(
            select(LibraryFile)
            .where(LibraryFile.file_path == str(path))
            .execution_options(populate_existing=True)
        )
        if (
            not manage
            and not root.allow_referenced_registrations
            and not (
                path_record
                and path_record.storage_mode == LibraryFileStorageMode.MANAGED
                and path_record.library_root_id == root.id
            )
        ):
            return "review", "The library root no longer allows referencing existing files."
        if path_record is not None and path_record.copy_issue_id is not None:
            if path_record.copy_issue_id == issue.id:
                return "unchanged", "Already registered as an additional digital copy."
            return "review", "This file is an additional digital copy of another issue."
        if path_record is not None and path_record.issue_id not in {None, issue.id}:
            return (
                "review",
                "This path is registered to another issue. "
                "Resolve the existing match through Import.",
            )
        # Refresh after taking the writer lock: another registration may have
        # committed while the filesystem checks ran.
        current = list(
            (
                await session.scalars(
                    select(LibraryFile)
                    .where(LibraryFile.issue_id == issue.id)
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        if [(f.id, f.file_path) for f in current] != existing_snapshot:
            return "review", "Ownership changed during the rescan. Rescan again."
        if manage or relocating:
            try:
                if await asyncio.to_thread(build_file_identity_signature, path) != signature:
                    return "review", "The file changed during inspection. Rescan again."
            except (OSError, ConfigurationError):
                return "review", "The file became unavailable. Check the mount and rescan."
            if relocating:
                if (
                    path_record
                    or not current
                    or current[0].file_path != item["moved_from"]
                    or not await asyncio.to_thread(missing, Path(current[0].file_path))
                    or await session.scalar(
                        select(ArchiveMetadataPublication.id)
                        .where(ArchiveMetadataPublication.active_file_id == current[0].id)
                        .limit(1)
                    )
                    is not None
                ):
                    return "review", "The previous registration changed or is busy. Rescan again."
            elif current or path_record or not item.get("verified_issue"):
                return "review", "Ownership changed during the rescan. Rescan again."
        if "placement_id" in item:
            return (
                "review",
                "Could not verify the previously placed edition. Review through Import.",
            )
        if "registered_id" in item:
            if "binding_proof" in item and not await still_verified(
                session,
                item["registered_id"],
                issue.id,
                item["registered_digest"],
                item["binding_proof"],
            ):
                return "review", "The verified binding changed during inspection. Rescan again."
            registered = current[0] if relocating else path_record
            placed = saved_publication(registered.naming_snapshot, issue.id) if registered else None
            if (
                not registered
                or registered.id != item["registered_id"]
                or registered.issue_id != issue.id
                or (placed.model_dump(mode="json") if placed else None)
                != item["registered_publication"]
                or (
                    "registered_managed" in item
                    and (registered.storage_mode == LibraryFileStorageMode.MANAGED)
                    != item["registered_managed"]
                )
                or await current_digest(session, registered) != item["registered_digest"]
            ):
                return "review", "The registered edition changed during the rescan. Rescan again."
            if issue.status == IssueStatus.OWNED and registered.file_format == file_format:
                if relocating:
                    if (
                        not proof
                        or registered.library_root_id != root.id
                        or (registered.storage_mode == LibraryFileStorageMode.MANAGED) != manage
                    ):
                        return "review", "The moved file needs review. Its ownership was preserved."
                    registered.file_path = str(path)
                    registered.file_name = path.name
                    registered.file_size = int(signature["size"])
                    registered.file_modified_at = datetime.fromtimestamp(stat.st_mtime, UTC)
                    registered.page_count = page_count
                    registered.source_signature = proof
                    return (
                        "repaired",
                        "Verified the moved file by checksum and preserved ownership.",
                    )
                if "size_check" in item and not await validate_size_use(
                    session, registered, issue, root, item, remember=remember_size
                ):
                    return "review", "The size approval changed during inspection. Rescan again."
                return "unchanged", "Existing edition verified."
            return "review", "The registered format or ownership changed. Review this edition."
        publication = None
        if "edition_target" in item:
            observed = await edition_observations(session, {issue.id})
            target = target_facts(issue.issue_type.value, issue.title, observed.get(issue.id, []))
            if target != item["edition_target"]:
                return "review", "The target edition changed during inspection. Rescan again."
            publication = resolve_publication(
                issue.id, issue.issue_type, target, item["edition_source"], reviewed=False
            )
        if path_record is not None:
            if path_record.issue_id is None and current:
                return "review", "This issue already has a registration. Review both file records."
            outcome = (
                "unchanged"
                if issue.status == IssueStatus.OWNED
                and path_record.issue_id == issue.id
                and path_record.file_format == file_format
                else "repaired"
            )
            path_record.issue_id = issue.id
            path_record.file_format = file_format
            path_record.page_count = page_count
            path_record.match_confidence = MatchConfidence.HIGH
            issue.status = IssueStatus.OWNED
            return outcome, "Existing file verified."
        if current:
            record = current[0]
            if (
                record.storage_mode == LibraryFileStorageMode.MANAGED
                or saved_publication(record.naming_snapshot, issue.id)
                or await current_digest(session, record)
                or not await asyncio.to_thread(missing, Path(record.file_path))
            ):
                return "review", "Cannot verify the original copy. Review through Import."
            if publication:
                record.naming_snapshot = {
                    **(record.naming_snapshot or {}),
                    "publication": publication.model_dump(mode="json", exclude_defaults=True),
                }
            record.file_path = str(path)
            record.file_name = path.name
            record.file_size = signature["size"]
            record.file_modified_at = datetime.fromtimestamp(stat.st_mtime, UTC)
            record.file_format = file_format
            record.page_count = page_count
            record.file_hash = None
            record.source_signature = signature
            record.storage_mode = LibraryFileStorageMode.REFERENCED
            record.library_root_id = root.id
            record.match_confidence = MatchConfidence.HIGH
            issue.status = IssueStatus.OWNED
            return (
                "repaired",
                "Missing file link repaired using a proven local match; source left unchanged.",
            )
        try:
            async with session.begin_nested():
                added = await register_library_file(
                    session,
                    path,
                    issue,
                    MatchConfidence.HIGH,
                    move_to_library=False,
                    rename=False,
                    normalize_to_cbz=False,
                    update_embedded_comicinfo_from_match=False,
                    storage_mode=LibraryFileStorageMode.MANAGED
                    if manage
                    else LibraryFileStorageMode.REFERENCED,
                    recover_existing_managed_artifact=manage,
                    library_root_id=root.id,
                    expected_source_signature=item["signature"],
                )
                if manage and proof:
                    if (
                        added.source_signature != signature
                        or added.file_path != str(path)
                        or added.file_hash != proof["content_digest"]
                    ):
                        raise ConfigurationError("Managed registration changed during inspection.")
                    added.original_metadata = originals
                    added.source_signature = proof
        except (OSError, ConfigurationError, ValidationError):
            return "review", "The file or library root changed. Check permissions and rescan."
        if publication:
            added.naming_snapshot = {
                **added.naming_snapshot,
                "publication": publication.model_dump(mode="json", exclude_defaults=True),
            }
        if manage:
            return "added", "Registered the verified file as managed without changing it."
        return "added", "Registered in place. Source file left unchanged."
