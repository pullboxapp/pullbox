"""File placement helpers for confirmed import review files."""

from __future__ import annotations

import asyncio
import os
import shutil
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import structlog
from sqlalchemy import func as sa_func
from sqlalchemy import select as sa_select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import joinedload, undefer

from pullbox.config import get_settings
from pullbox.core.exceptions import (
    ConfigurationError,
    ImportDestinationValidationError,
    JobCancelledError,
    JobPausedError,
    ValidationError,
)
from pullbox.core.file_ops import LibraryFileRegistrationOutcome
from pullbox.core.file_safety import classify_resource_safety_exception
from pullbox.core.import_resources import bounded_async_map
from pullbox.core.issue_numbers import (
    issue_number_text_matches_numeric,
    normalize_issue_number_text,
)
from pullbox.core.library_file_ownership import (
    ReferencedFileValidationError,
    build_file_identity_signature,
    build_managed_placement_signature,
    validate_file_identity_signature,
)
from pullbox.core.sqlite_lock import (
    SQLITE_LOCK_RETRY_ATTEMPTS,
    is_sqlite_locked_error,
    sqlite_lock_retry_delay,
)
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportFileHandlingMode,
    ImportJobAction,
    ImportSourceType,
)
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, MatchConfidence
from pullbox.models.series import Series
from pullbox.services.file_variants import follow_verified_placement, placement
from pullbox.services.import_adoption_evidence import originals_digest, verify_adoption_source
from pullbox.services.import_comicinfo_pair import ImportPairReviewError
from pullbox.services.import_file_match_targets import (
    PROVIDER_MISSING_ISSUE_PLACEHOLDER_KIND,
    PROVIDER_ZERO_ISSUE_PLACEHOLDER_KIND,
)
from pullbox.services.import_file_resolution import (
    load_importable_files,
    load_issue_lookup_for_series,
)
from pullbox.services.import_file_selection import set_review_file_selection
from pullbox.services.import_folder_adoption import apply_import_series_folder_adoption
from pullbox.services.import_job_actions import seed_action_sequence_cache
from pullbox.services.import_metron_matching import (
    file_metron_evidence,
    revalidate_metron_import_target,
)
from pullbox.services.import_mixed_comicvine import mixed_comicvine_target_conflict
from pullbox.services.import_mylar_followup import recorded_mylar_series
from pullbox.services.import_mylar_native_identity import mylar_placement_conflict
from pullbox.services.import_naming_identity import file_evidence
from pullbox.services.import_placement_edition import placement_publication
from pullbox.services.import_placement_recovery import (
    has_completed_direct_move_placement_record,
)
from pullbox.services.import_recovery_source import refresh_recovery_source
from pullbox.services.import_referenced_sources import revalidate_mylar_in_place_file_root
from pullbox.services.import_safety_diagnostics import build_import_safety_diagnostics
from pullbox.services.import_xml_identity_conflict import local_comicvine_conflict
from pullbox.services.naming_identity import path_conflict
from pullbox.utilities.settings import restore_file_from_utility_trash

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from pullbox.models.import_job import ImportedSeries, ImportJob
    from pullbox.services.import_file_execution_protocols import (
        ApplyComicInfoFunc,
        BuildComicInfoPayloadFunc,
        CleanupPreparedFileFunc,
        LoadIngestPolicyFunc,
        LoadMediaSettingsFunc,
        LoadPermissionPolicyFunc,
        LoadTrashDirFunc,
        LogEventFunc,
        MoveToTrashFunc,
        PrepareImportFileFunc,
        RaiseIfCancelledFunc,
        RecordActionFunc,
        RegisterLibraryFileFunc,
        ReportFileProgressFunc,
    )
    from pullbox.services.import_file_preparation import PreparedImportFile

logger = structlog.get_logger(__name__)
_COMICINFO_METADATA_PROGRESS_HEARTBEAT_SECONDS = 5.0
_COMICINFO_METADATA_STAGE = "comicinfo_metadata"
_COMICINFO_ENRICHMENT_DIAGNOSTIC_KEY = "comicinfo_enrichment"

_MATCH_CONFIDENCE_MAP: dict[str, MatchConfidence] = {
    "high": MatchConfidence.HIGH,
    "medium": MatchConfidence.MEDIUM,
    "low": MatchConfidence.LOW,
}


@dataclass(frozen=True, slots=True)
class _PlaceholderIssueTarget:
    issue_number: float
    issue_number_text: str | None
    issue_type: IssueType
    issue_title: str | None
    metadata_source: str


@dataclass(frozen=True, slots=True)
class _VerifiedLibraryAdoption:
    rollback_snapshot: dict[str, object]
    previous_placement: str
    original_metadata: dict[str, str] | None
    source_signature: dict[str, object]
    checksum: str


def _library_adoption_mapping(value: object) -> dict[str, object] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ConfigurationError("Clean-library adoption evidence is invalid. Preview it again.")
    return dict(value)


def _library_adoption_positive_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigurationError(f"Clean-library adoption {label} is invalid. Preview it again.")
    return value


async def _load_verified_library_adoption(
    session: AsyncSession,
    *,
    job: ImportJob,
    imported_file: ImportedFile,
    issue: Issue,
) -> _VerifiedLibraryAdoption | None:
    evidence = _library_adoption_mapping(
        dict(imported_file.diagnostics or {}).get("library_adoption")
    )
    if evidence is None:
        return None
    if evidence.get("schema_version") != 1 or evidence.get("source_preserved") is not True:
        raise ConfigurationError("Clean-library adoption evidence is invalid. Preview it again.")
    if evidence.get("source_storage_mode") != LibraryFileStorageMode.REFERENCED.value:
        raise ConfigurationError("Only referenced library files can be adopted safely.")

    source_imported_file_id = _library_adoption_positive_int(
        evidence.get("source_imported_file_id"),
        "source import file",
    )
    source_library_file_id = _library_adoption_positive_int(
        evidence.get("source_library_file_id"),
        "source library file",
    )
    source_library_root_id = _library_adoption_positive_int(
        evidence.get("source_library_root_id"),
        "source library root",
    )
    source_job_id = _library_adoption_positive_int(
        evidence.get("source_import_job_id"),
        "source import job",
    )
    if (
        job.file_handling_mode is not ImportFileHandlingMode.MANAGED_COPY
        or not job.source_preserved
        or (job.effective_transfer_method or job.transfer_method) != "copy"
    ):
        raise ConfigurationError(
            "Clean-library adoption evidence is attached to the wrong import job."
        )
    source_path = evidence.get("source_path")
    expected_signature = evidence.get("source_signature")
    if not isinstance(source_path, str) or not source_path:
        raise ConfigurationError("Clean-library adoption source path is invalid.")
    if not isinstance(expected_signature, dict) or not expected_signature:
        raise ConfigurationError("Clean-library adoption source evidence is missing.")

    source_imported_file = await session.get(ImportedFile, source_imported_file_id)
    source_library_file = await session.get(
        LibraryFile,
        source_library_file_id,
        options=(undefer(LibraryFile.original_metadata),),
        populate_existing=True,
    )
    source_series = await session.get(Series, issue.series_id)
    if (
        source_imported_file is None
        or source_imported_file.import_job_id != source_job_id
        or source_imported_file.status is not ImportedFileStatus.IMPORTED
        or source_imported_file.library_file_id != source_library_file_id
        or source_imported_file.matched_issue_id != issue.id
        or source_imported_file.file_path != source_path
        or source_series is None
    ):
        raise ConfigurationError(
            "The original import reference changed after preview. Preview it again."
        )
    if (
        source_library_file is None
        or source_library_file.storage_mode is not LibraryFileStorageMode.REFERENCED
        or source_library_file.issue_id != issue.id
        or source_library_file.library_root_id != source_library_root_id
        or source_library_file.file_path != source_path
        or imported_file.file_path != source_path
        or dict(source_library_file.source_signature or {}) != expected_signature
    ):
        raise ConfigurationError(
            "The referenced library file changed after preview. Preview it again."
        )
    checksum = await verify_adoption_source(
        Path(source_path),
        expected_signature,
        source_library_file.file_hash,
        source_imported_file.content_hash,
        imported_file.content_hash,
    )
    # The placement-start journal commits this with the new import row. A
    # resumed copy must verify the same bytes, even for a stat-only reference.
    imported_file.content_hash = checksum
    return _VerifiedLibraryAdoption(
        previous_placement=placement(source_library_file),
        original_metadata=source_library_file.original_metadata,
        source_signature=expected_signature,
        checksum=checksum,
        rollback_snapshot={
            "schema_version": 2,
            "source_checksum": checksum,
            "page_count": source_library_file.page_count,
            "had_original_metadata": source_library_file.original_metadata is not None,
            "source_imported_file_id": source_imported_file_id,
            "source_library_file_id": source_library_file_id,
            "file_path": source_library_file.file_path,
            "file_name": source_library_file.file_name,
            "file_size": source_library_file.file_size,
            "file_format": source_library_file.file_format.value,
            "file_hash": source_library_file.file_hash,
            "file_modified_at": source_library_file.file_modified_at.isoformat(),
            "match_confidence": source_library_file.match_confidence.value,
            "parsed_series": source_library_file.parsed_series,
            "parsed_issue_number": source_library_file.parsed_issue_number,
            "parsed_year": source_library_file.parsed_year,
            "parsed_publisher": source_library_file.parsed_publisher,
            "has_comicinfo": source_library_file.has_comicinfo,
            "naming_snapshot": dict(source_library_file.naming_snapshot or {}),
            "storage_mode": source_library_file.storage_mode.value,
            "source_signature": dict(source_library_file.source_signature or {}),
            "issue_id": source_library_file.issue_id,
            "library_root_id": source_library_file.library_root_id,
            "source_series_id": source_series.id,
            "previous_series_path": source_series.path,
            "previous_series_library_root_id": source_series.library_root_id,
            "previous_series_preferred_library_root_id": (source_series.preferred_library_root_id),
        },
    )


async def _finish_library_adoption(
    session: AsyncSession, adoption: _VerifiedLibraryAdoption, file: LibraryFile, issue: Issue
) -> None:
    from pullbox.services.story_arc_sync_queue import register_clean_library_change

    snapshot = adoption.rollback_snapshot
    if (
        file.id != snapshot["source_library_file_id"]
        or file.storage_mode is not LibraryFileStorageMode.MANAGED
        or file.issue_id != issue.id
        or issue.series_id != snapshot["source_series_id"]
    ):
        raise ConfigurationError("The clean-library file owner changed. Review the reference.")
    series = await session.get(Series, issue.series_id)
    if series is None:  # pragma: no cover - issue FK guarantees this
        raise ConfigurationError("The clean-library series no longer exists.")
    if adoption.original_metadata is not None:
        file.original_metadata = adoption.original_metadata
    await follow_verified_placement(session, file, adoption.previous_placement)
    await register_clean_library_change(
        session,
        file,
        before=str(snapshot["file_path"]),
        previous_digest=adoption.checksum,
        verified_digest=file.file_hash,
    )
    series.path = str(Path(file.file_path).parent)
    series.library_root_id = file.library_root_id
    series.preferred_library_root_id = file.library_root_id
    snapshot.update(
        {
            "installed_placement": placement(file),
            "installed_originals_digest": originals_digest(file.original_metadata),
            "installed_series_path": series.path,
            "installed_series_library_root_id": series.library_root_id,
            "installed_series_preferred_library_root_id": series.preferred_library_root_id,
        }
    )


def _cleanup_failed_library_artifact(
    *,
    destination_path: Path | None,
    original_source: Path | None,
    original_trash_path: Path | None,
    transfer_method: str | None,
    storage_mode: str | None,
    created_series_folder: bool,
    created_series_folder_path: Path | None,
    expected_destination_signature: dict[str, object] | None,
    created_directory_paths: tuple[Path, ...] = (),
    directory_ownership_boundary_path: Path | None = None,
) -> bool:
    """Best-effort cleanup when import fails after the library artifact was placed."""
    if storage_mode == "referenced" or transfer_method == "leave_in_place":
        return False

    destination_matches = _destination_matches_signature(
        destination_path,
        expected_destination_signature,
    )
    destination_exists = bool(destination_path is not None and os.path.lexists(destination_path))
    destination_preserved = destination_exists and not destination_matches
    source_reappeared = bool(
        transfer_method == "move"
        and original_source is not None
        and os.path.lexists(original_source)
        and (
            (
                destination_path is not None
                and os.path.lexists(destination_path)
                and original_source.resolve(strict=False) != destination_path.resolve(strict=False)
            )
            or (original_trash_path is not None and os.path.lexists(original_trash_path))
        )
    )
    if source_reappeared:
        # The source path may now contain a different user-owned artifact. Never
        # let failure cleanup replace it or discard a proven destination/trash copy.
        return True

    if (
        original_trash_path is not None
        and original_source is not None
        and os.path.lexists(original_trash_path)
    ):
        restore_file_from_utility_trash(original_trash_path, original_source)
        if (
            destination_matches
            and destination_path is not None
            and os.path.lexists(destination_path)
        ):
            destination_path.unlink(missing_ok=True)
    elif (
        transfer_method in {"move", "leave_in_place"}
        and destination_matches
        and destination_path is not None
        and original_source is not None
        and destination_path != original_source
    ):
        original_source.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(destination_path), str(original_source))
    elif destination_matches and destination_path is not None:
        destination_path.unlink(missing_ok=True)

    if not destination_preserved:
        owned_directories: tuple[Path, ...] = ()
        if created_directory_paths and directory_ownership_boundary_path is not None:
            owned_directories = _validated_created_directory_paths(
                created_directory_paths,
                boundary_path=directory_ownership_boundary_path,
                destination_parent=destination_path.parent
                if destination_path is not None
                else None,
            )
        elif (
            created_series_folder
            and created_series_folder_path is not None
            and destination_path is not None
        ):
            try:
                if created_series_folder_path.resolve(
                    strict=False
                ) == destination_path.parent.resolve(strict=False):
                    owned_directories = (created_series_folder_path,)
            except (OSError, RuntimeError):
                owned_directories = ()
        for directory in sorted(
            set(owned_directories),
            key=lambda path: len(path.parts),
            reverse=True,
        ):
            try:
                directory.rmdir()
            except (FileNotFoundError, OSError):
                continue
    return destination_preserved


def _validated_created_directory_paths(
    paths: tuple[Path, ...],
    *,
    boundary_path: Path,
    destination_parent: Path | None,
) -> tuple[Path, ...]:
    """Return only exact import-owned descendants on the destination chain."""
    if destination_parent is None:
        return ()
    try:
        boundary_resolved = boundary_path.resolve(strict=False)
        destination_resolved = destination_parent.resolve(strict=False)
        destination_relative = destination_resolved.relative_to(boundary_resolved)
    except (OSError, RuntimeError, ValueError):
        return ()
    if not destination_relative.parts:
        return ()

    validated: list[Path] = []
    for path in paths:
        try:
            path_resolved = path.resolve(strict=False)
            relative = path_resolved.relative_to(boundary_resolved)
            destination_resolved.relative_to(path_resolved)
        except (OSError, RuntimeError, ValueError):
            continue
        if relative.parts:
            validated.append(path)
    return tuple(validated)


def _destination_matches_signature(
    destination_path: Path | None,
    expected_signature: dict[str, object] | None,
) -> bool:
    if destination_path is None or not os.path.lexists(destination_path) or not expected_signature:
        return False
    try:
        return build_managed_placement_signature(destination_path) == expected_signature
    except (ConfigurationError, OSError, RuntimeError, ValueError):
        return False


def _revalidate_managed_import_source(
    source_path: Path,
    expected_signature: dict[str, object],
) -> None:
    try:
        current_signature = build_file_identity_signature(source_path)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ReferencedFileValidationError(
            "source_missing",
            "Managed-copy source is missing or unavailable. Rescan before retrying.",
        ) from exc
    validate_file_identity_signature(expected_signature, current_signature)


def _mylar_managed_source_boundary(source_path: Path, series_folder: str) -> Path:
    """Use the series folder only when it actually contains this recorded issue."""
    if not series_folder:
        return source_path.parent
    candidate = Path(series_folder)
    try:
        lexical_source = source_path.expanduser().absolute()
        lexical_candidate = candidate.expanduser().absolute()
        resolved_source = source_path.expanduser().resolve(strict=False)
        resolved_candidate = candidate.expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return source_path.parent
    if lexical_source.is_relative_to(lexical_candidate) and resolved_source.is_relative_to(
        resolved_candidate
    ):
        return candidate
    return source_path.parent


async def _load_issue_for_processing(
    session: AsyncSession,
    issue_id: int,
) -> Issue | None:
    result = await session.execute(
        sa_select(Issue)
        .options(joinedload(Issue.series).joinedload(Series.publisher))
        .where(Issue.id == issue_id)
    )
    return result.scalars().first()


async def _load_imported_file_for_processing(
    session: AsyncSession,
    imported_file_id: int,
) -> ImportedFile | None:
    return await session.get(ImportedFile, imported_file_id)


def _resolve_import_file_issue_id(
    imp_file: ImportedFile,
    *,
    cv_id_to_issue_id: dict[int, int],
    exact_number_to_issue_id: dict[str, int],
    number_to_issue_id: dict[float, int],
) -> int | None:
    if imp_file.matched_issue_id is not None:
        return imp_file.matched_issue_id

    if imp_file.matched_issue_cv_id:
        resolved_issue_id = cv_id_to_issue_id.get(imp_file.matched_issue_cv_id)
        if resolved_issue_id is not None:
            return resolved_issue_id

    if imp_file.comicvine_issue_id:
        resolved_issue_id = cv_id_to_issue_id.get(imp_file.comicvine_issue_id)
        if resolved_issue_id is not None:
            return resolved_issue_id

    placeholder_target = _placeholder_issue_target_from_diagnostics(imp_file)
    if placeholder_target is not None:
        if placeholder_target.issue_number_text is not None:
            return exact_number_to_issue_id.get(placeholder_target.issue_number_text)
        return number_to_issue_id.get(placeholder_target.issue_number)

    if imp_file.issue_number_raw and imp_file.parsed_issue_number is not None:
        with suppress(ValueError):
            exact_issue_number = normalize_issue_number_text(imp_file.issue_number_raw)
            if issue_number_text_matches_numeric(
                imp_file.parsed_issue_number,
                exact_issue_number,
            ):
                return exact_number_to_issue_id.get(exact_issue_number)

    if imp_file.parsed_issue_number is not None:
        return number_to_issue_id.get(imp_file.parsed_issue_number)

    return None


def _prepared_file_name_collision_key(job: ImportJob, imp_file: ImportedFile) -> str:
    """Return the basename workers may hand to the library target resolver."""
    file_name = str(imp_file.file_name or Path(str(imp_file.file_path)).name)
    path = Path(file_name)
    if (
        job.move_to_library
        and (job.convert_to_preferred_format or job.update_embedded_comicinfo_from_match)
        and path.suffix.lower() != ".cbz"
    ):
        path = path.with_suffix(".cbz")
    return path.name.casefold()


async def _requires_serial_file_processing(
    session: AsyncSession,
    job: ImportJob,
    *,
    resolved_series_id: int,
    importable_files: list[ImportedFile],
) -> bool:
    cv_id_to_issue, exact_number_to_issue, number_to_issue = await load_issue_lookup_for_series(
        session,
        resolved_series_id,
    )
    cv_id_to_issue_id = {
        comicvine_id: issue.id
        for comicvine_id, issue in cv_id_to_issue.items()
        if issue.id is not None
    }
    number_to_issue_id = {
        issue_number: issue.id
        for issue_number, issue in number_to_issue.items()
        if issue.id is not None
    }
    exact_number_to_issue_id = {
        issue_number: issue.id
        for issue_number, issue in exact_number_to_issue.items()
        if issue.id is not None
    }
    seen_issue_ids: set[int] = set()
    seen_file_names: set[str] = set()
    for imp_file in importable_files:
        file_name_key = _prepared_file_name_collision_key(job, imp_file)
        if file_name_key in seen_file_names:
            return True
        seen_file_names.add(file_name_key)

        resolved_issue_id = _resolve_import_file_issue_id(
            imp_file,
            cv_id_to_issue_id=cv_id_to_issue_id,
            exact_number_to_issue_id=exact_number_to_issue_id,
            number_to_issue_id=number_to_issue_id,
        )
        if resolved_issue_id is None:
            continue
        if resolved_issue_id in seen_issue_ids:
            return True
        seen_issue_ids.add(resolved_issue_id)
    return False


def _placeholder_issue_target_from_diagnostics(
    imp_file: ImportedFile,
) -> _PlaceholderIssueTarget | None:
    diagnostics = imp_file.diagnostics if isinstance(imp_file.diagnostics, dict) else {}
    kind = diagnostics.get("kind")
    if kind not in {
        PROVIDER_ZERO_ISSUE_PLACEHOLDER_KIND,
        PROVIDER_MISSING_ISSUE_PLACEHOLDER_KIND,
    }:
        return None
    try:
        target_issue_number = diagnostics.get("target_issue_number")
        if not isinstance(target_issue_number, int | float | str):
            return None
        issue_number = float(target_issue_number)
        issue_type = IssueType(str(diagnostics.get("target_issue_type")))
    except (TypeError, ValueError):
        return None
    issue_number_text: str | None = None
    if imp_file.issue_number_raw:
        with suppress(ValueError):
            normalized_text = normalize_issue_number_text(imp_file.issue_number_raw)
            if issue_number_text_matches_numeric(issue_number, normalized_text):
                issue_number_text = normalized_text
    issue_title = diagnostics.get("target_issue_title")
    return _PlaceholderIssueTarget(
        issue_number=issue_number,
        issue_number_text=issue_number_text,
        issue_type=issue_type,
        issue_title=str(issue_title) if issue_title else None,
        metadata_source=(
            "provisional_import"
            if kind == PROVIDER_MISSING_ISSUE_PLACEHOLDER_KIND
            else "import_placeholder"
        ),
    )


async def _ensure_placeholder_issue_targets(
    session: AsyncSession,
    *,
    series_id: int,
    importable_files: list[ImportedFile],
    provider_series: ImportedSeries | None = None,
) -> bool:
    placeholder_targets = [
        (imp_file, target)
        for imp_file in importable_files
        if (target := _placeholder_issue_target_from_diagnostics(imp_file)) is not None
    ]
    if not placeholder_targets:
        return False

    issues_result = await session.execute(sa_select(Issue).where(Issue.series_id == series_id))
    existing_issues = list(issues_result.scalars().all())
    existing_by_exact = {issue.effective_issue_number_text: issue for issue in existing_issues}
    existing_by_number: dict[float, list[Issue]] = {}
    for issue in existing_issues:
        existing_by_number.setdefault(issue.issue_number, []).append(issue)
    created_count = 0
    confirmed_missing = 0
    for imp_file, target in placeholder_targets:
        if target.issue_number_text is not None:
            existing = existing_by_exact.get(target.issue_number_text)
        else:
            numeric_candidates = existing_by_number.get(target.issue_number, [])
            if len(numeric_candidates) > 1:
                continue
            existing = numeric_candidates[0] if numeric_candidates else None
        if existing is not None:
            if target.issue_number_text is not None and existing.issue_number_text is None:
                existing.issue_number_text = target.issue_number_text
            if existing.issue_type == IssueType.ISSUE:
                existing.issue_type = target.issue_type
            if target.issue_title and not existing.title:
                existing.title = target.issue_title
            continue
        issue = Issue(
            series_id=series_id,
            comicvine_id=None,
            issue_number=target.issue_number,
            title=target.issue_title,
            issue_type=target.issue_type,
            status=IssueStatus.SKIPPED,
            metadata_source=target.metadata_source,
        )
        if target.issue_number_text is not None:
            issue.issue_number_text = target.issue_number_text
        session.add(issue)
        existing_by_exact[issue.effective_issue_number_text] = issue
        existing_by_number.setdefault(target.issue_number, []).append(issue)
        created_count += 1
        if (
            target.metadata_source == "provisional_import"
            and imp_file.match_method == "import_reconcile_provisional_issue"
        ):
            confirmed_missing += 1

    if created_count:
        series = await session.get(Series, series_id)
        if series is not None:
            # A designation like #100 can follow #5. Preserve a larger known catalog.
            known = int(series.issue_count or 0)
            if (
                not existing_issues
                and provider_series is not None
                and series.comicvine_id
                and provider_series.cv_id == series.comicvine_id
                and provider_series.cv_issue_count == known
            ):
                # With no rows loaded, only explicit confirmations prove additions to that total.
                known += confirmed_missing
            series.issue_count = max(known, len(existing_issues) + created_count)
    await session.flush()
    return True


def _registration_outcome(
    result: LibraryFile | LibraryFileRegistrationOutcome,
) -> tuple[LibraryFile, LibraryFileRegistrationOutcome | None]:
    if isinstance(result, LibraryFileRegistrationOutcome):
        return result.library_file, result
    return result, None


def _permission_restore_payload(
    registration: LibraryFileRegistrationOutcome | None,
    *,
    original_source: Path,
    transfer_method: str,
) -> list[dict[str, object]]:
    if registration is None or transfer_method not in {"hardlink", "symlink"}:
        return []

    restore_entries: list[dict[str, str | int]] = []
    for result in registration.permission_results:
        if (
            result.action.value != "applied"
            or result.previous_mode is None
            or result.target_kind.value not in {"file", "hardlink", "symlink"}
        ):
            continue
        restore_entries.append(
            {
                "path": str(original_source),
                "mode": int(result.previous_mode),
            }
        )

    deduped: list[dict[str, object]] = []
    seen: set[tuple[str, int]] = set()
    for entry in restore_entries:
        key = (str(entry["path"]), int(cast("int", entry["mode"])))
        if key in seen:
            continue
        seen.add(key)
        deduped.append({"path": entry["path"], "mode": entry["mode"]})
    return deduped


async def _build_comicinfo_payload_with_progress(
    session: AsyncSession,
    issue: Issue,
    *,
    source_path: Path,
    build_comicinfo_payload: BuildComicInfoPayloadFunc,
    report_file_progress: ReportFileProgressFunc | None,
    imp_file: ImportedFile,
    file_index: int,
    total_files: int,
    defer_issue_enrichment: bool = False,
) -> dict[str, Any]:
    """Build ComicInfo data while keeping Step 4 visibly alive."""
    if report_file_progress is None:
        if defer_issue_enrichment:
            return await build_comicinfo_payload(
                session,
                issue,
                source_path=source_path,
                defer_issue_enrichment=True,
            )
        return await build_comicinfo_payload(
            session,
            issue,
            source_path=source_path,
        )

    async def _emit_metadata_progress(current: int) -> None:
        await report_file_progress(
            imp_file=imp_file,
            file_index=file_index,
            total_files=total_files,
            stage=_COMICINFO_METADATA_STAGE,
            current=current,
            total=1,
            unit="steps",
            live_only=True,
        )

    await _emit_metadata_progress(0)
    if defer_issue_enrichment:
        payload_task = asyncio.create_task(
            build_comicinfo_payload(
                session,
                issue,
                source_path=source_path,
                defer_issue_enrichment=True,
            )
        )
    else:
        payload_task = asyncio.create_task(
            build_comicinfo_payload(
                session,
                issue,
                source_path=source_path,
            )
        )
    try:
        while True:
            try:
                payload = await asyncio.wait_for(
                    asyncio.shield(payload_task),
                    timeout=_COMICINFO_METADATA_PROGRESS_HEARTBEAT_SECONDS,
                )
            except TimeoutError:
                if payload_task.done():
                    payload = payload_task.result()
                    await _emit_metadata_progress(1)
                    return payload
                await _emit_metadata_progress(0)
                continue
            await _emit_metadata_progress(1)
            return payload
    except BaseException:
        if not payload_task.done():
            payload_task.cancel()
            with suppress(BaseException):
                await payload_task
        raise


async def process_import_series_files(
    session: AsyncSession,
    job: ImportJob,
    item: ImportedSeries,
    *,
    duplicate_mode: bool = False,
    series_id_override: int | None = None,
    load_media_settings: LoadMediaSettingsFunc,
    load_trash_dir: LoadTrashDirFunc,
    load_ingest_policy: LoadIngestPolicyFunc,
    load_permission_policy: LoadPermissionPolicyFunc,
    raise_if_cancelled: RaiseIfCancelledFunc,
    prepare_file: PrepareImportFileFunc,
    build_comicinfo_payload: BuildComicInfoPayloadFunc,
    apply_comicinfo: ApplyComicInfoFunc,
    cleanup_prepared_file: CleanupPreparedFileFunc,
    record_action: RecordActionFunc,
    log_event: LogEventFunc,
    register_file: RegisterLibraryFileFunc,
    move_to_trash: MoveToTrashFunc,
    report_file_progress: ReportFileProgressFunc | None = None,
    defer_comicinfo_enrichment: bool = False,
    revalidate_managed_sources: bool = False,
    file_worker_count: int = 1,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    _file_ids_override: list[int] | None = None,
    _file_index_by_id: dict[int, int] | None = None,
    _total_file_count: int | None = None,
    _update_item_counters: bool = True,
    _setup_placeholder_targets: bool = True,
) -> tuple[int, int]:
    """Register selected import files into the library and update row counters."""
    if _file_ids_override is None:
        importable_files = await load_importable_files(
            session,
            item,
            duplicate_mode=duplicate_mode,
        )
    else:
        importable_files = [
            imp_file
            for imp_file_id in _file_ids_override
            if (imp_file := await session.get(ImportedFile, imp_file_id)) is not None
        ]
    if not importable_files:
        return 0, 0
    importable_file_ids = [imp_file.id for imp_file in importable_files]

    resolved_series_id = series_id_override or item.series_id
    if resolved_series_id is None:
        raise ValueError("Resolved series id is required before importing files")
    item_id = item.id
    job_id = job.id
    in_place = job.file_handling_mode == ImportFileHandlingMode.IN_PLACE
    sqlite_reference_processing = (
        in_place and session.bind is not None and session.bind.dialect.name == "sqlite"
    )
    move_to_library = not in_place
    transfer_method = (
        "leave_in_place" if in_place else job.effective_transfer_method or job.transfer_method
    )
    storage_mode = LibraryFileStorageMode.REFERENCED if in_place else LibraryFileStorageMode.MANAGED
    target_library_root_id = job.target_library_root_id
    update_embedded_comicinfo_from_match = bool(job.update_embedded_comicinfo_from_match)
    ingest_policy = await load_ingest_policy(session, job)

    if _file_ids_override is None:
        await apply_import_series_folder_adoption(
            session,
            job,
            item,
            importable_files,
            resolved_series_id=resolved_series_id,
            ingest_policy=ingest_policy,
            record_action=record_action,
            log_event=log_event,
        )

    placeholder_progress_live_only = False
    if _setup_placeholder_targets:
        placeholder_progress_live_only = await _ensure_placeholder_issue_targets(
            session,
            series_id=resolved_series_id,
            importable_files=importable_files,
            provider_series=item,
        )

    effective_worker_count = max(int(file_worker_count or 1), 1)
    if sqlite_reference_processing:
        # Referencing files is write-heavy, not transfer-heavy. Competing SQLite
        # writers add lock waits rather than throughput; isolate each file retry.
        effective_worker_count = 1
    parallel_processing_available = (
        _file_ids_override is None
        and session_factory is not None
        and (
            sqlite_reference_processing
            or (effective_worker_count > 1 and len(importable_file_ids) > 1)
        )
    )
    if parallel_processing_available and (
        sqlite_reference_processing
        or not await _requires_serial_file_processing(
            session,
            job,
            resolved_series_id=resolved_series_id,
            importable_files=importable_files,
        )
    ):
        assert session_factory is not None
        await session.commit()
        file_index_by_id = {
            int(imp_file_id): index
            for index, imp_file_id in enumerate(importable_file_ids, start=1)
        }
        record_action_lock = asyncio.Lock()
        next_action_sequence = int(
            await session.scalar(
                sa_select(sa_func.max(ImportJobAction.sequence_no)).where(
                    ImportJobAction.import_job_id == job_id
                )
            )
            or 0
        )

        async def locked_record_action(
            session: AsyncSession,
            job: ImportJob,
            *,
            phase: str,
            action_type: str,
            payload: dict[str, Any],
        ) -> ImportJobAction:
            nonlocal next_action_sequence
            async with record_action_lock:
                next_action_sequence += 1
                seed_action_sequence_cache(
                    session,
                    int(job.id),
                    last_sequence=next_action_sequence - 1,
                )
                action = await record_action(
                    session,
                    job,
                    phase=phase,
                    action_type=action_type,
                    payload=payload,
                )
                action.sequence_no = next_action_sequence
                await session.flush()
                return action

        await session.commit()

        async def process_one_file_attempt(imp_file_id: int) -> tuple[int, int]:
            async with session_factory() as worker_session:
                worker_job = await worker_session.get(type(job), job_id)
                worker_item = await worker_session.get(type(item), item_id)
                if worker_job is None or worker_item is None:
                    raise ValueError("Import job or series disappeared during file processing")
                return await process_import_series_files(
                    worker_session,
                    worker_job,
                    worker_item,
                    duplicate_mode=duplicate_mode,
                    series_id_override=resolved_series_id,
                    load_media_settings=load_media_settings,
                    load_trash_dir=load_trash_dir,
                    load_ingest_policy=load_ingest_policy,
                    load_permission_policy=load_permission_policy,
                    raise_if_cancelled=raise_if_cancelled,
                    prepare_file=prepare_file,
                    build_comicinfo_payload=build_comicinfo_payload,
                    apply_comicinfo=apply_comicinfo,
                    cleanup_prepared_file=cleanup_prepared_file,
                    record_action=locked_record_action,
                    log_event=log_event,
                    register_file=register_file,
                    move_to_trash=move_to_trash,
                    report_file_progress=report_file_progress,
                    defer_comicinfo_enrichment=defer_comicinfo_enrichment,
                    revalidate_managed_sources=revalidate_managed_sources,
                    file_worker_count=1,
                    session_factory=None,
                    _file_ids_override=[imp_file_id],
                    _file_index_by_id=file_index_by_id,
                    _total_file_count=len(importable_file_ids),
                    _update_item_counters=False,
                    _setup_placeholder_targets=False,
                )

        async def process_one_file(imp_file_id: int) -> tuple[int, int]:
            for attempt in range(1, SQLITE_LOCK_RETRY_ATTEMPTS + 1):
                try:
                    return await process_one_file_attempt(imp_file_id)
                except OperationalError as exc:
                    if not sqlite_reference_processing or not is_sqlite_locked_error(exc):
                        raise
                    if attempt == SQLITE_LOCK_RETRY_ATTEMPTS:
                        raise JobPausedError(
                            "Import paused because the database is busy. Confirmed matches "
                            "are preserved; resume the import when database activity settles."
                        ) from exc
                    logger.warning(
                        "import_reference_retrying_after_sqlite_lock",
                        job_id=job_id,
                        imported_file_id=imp_file_id,
                        attempt=attempt,
                        max_attempts=SQLITE_LOCK_RETRY_ATTEMPTS,
                    )
                    # The attempt session is closed before waiting. A fresh
                    # transaction rechecks control requests and source identity.
                    await asyncio.sleep(sqlite_lock_retry_delay(attempt))
            raise RuntimeError("Import reference retry loop ended unexpectedly")

        files_imported = 0
        files_failed = 0
        async with bounded_async_map(
            process_one_file,
            importable_file_ids,
            workers=effective_worker_count,
        ) as results:
            async for imported, failed in results:
                files_imported += imported
                files_failed += failed
        reloaded_item = await session.get(type(item), item_id)
        if reloaded_item is not None:
            item = reloaded_item
        if _update_item_counters:
            files_safety_blocked = int(
                await session.scalar(
                    sa_select(sa_func.count())
                    .select_from(ImportedFile)
                    .where(
                        ImportedFile.import_series_id == item_id,
                        ImportedFile.status == ImportedFileStatus.SAFETY_BLOCKED,
                    )
                )
                or 0
            )
            item.files_imported = files_imported
            item.files_failed = files_failed
            diagnostics = dict(item.diagnostics or {})
            if files_safety_blocked:
                diagnostics["safety_blocked_files"] = files_safety_blocked
            else:
                diagnostics.pop("safety_blocked_files", None)
            item.diagnostics = diagnostics
            await session.flush()
        return files_imported, files_failed

    cv_id_to_issue, exact_number_to_issue, number_to_issue = await load_issue_lookup_for_series(
        session,
        resolved_series_id,
    )
    cv_id_to_issue_id = {
        comicvine_id: issue.id
        for comicvine_id, issue in cv_id_to_issue.items()
        if issue.id is not None
    }
    number_to_issue_id = {
        issue_number: issue.id
        for issue_number, issue in number_to_issue.items()
        if issue.id is not None
    }
    exact_number_to_issue_id = {
        issue_number: issue.id
        for issue_number, issue in exact_number_to_issue.items()
        if issue.id is not None
    }

    media_settings = await load_media_settings(session, job)
    skip_existing_enabled = media_settings["skip_existing_files"].lower() == "true"
    permission_policy = await load_permission_policy(session, job)
    issue_ids = {
        issue.id
        for issue in [
            *cv_id_to_issue.values(),
            *exact_number_to_issue.values(),
            *number_to_issue.values(),
        ]
        if issue.id
    }
    owned_issue_ids = (
        await _load_owned_issue_ids(session, issue_ids) if skip_existing_enabled else set()
    )
    comicinfo_payload_cache: dict[tuple[int, str], dict[str, Any]] = {}

    files_imported = 0
    files_failed = 0
    files_safety_blocked = 0

    total_importable_files = _total_file_count or len(importable_file_ids)

    for local_file_index, imp_file_id in enumerate(importable_file_ids, start=1):
        file_index = (
            _file_index_by_id.get(int(imp_file_id), local_file_index)
            if _file_index_by_id is not None
            else local_file_index
        )
        prepared: PreparedImportFile | None = None
        placed_destination_path: Path | None = None
        placed_destination_signature: dict[str, object] | None = None
        placed_series_folder_created = False
        placed_series_folder_path: Path | None = None
        placed_created_directory_paths: tuple[Path, ...] = ()
        placed_directory_ownership_boundary_path: Path | None = None
        placed_storage_mode = "referenced" if not move_to_library else "managed"
        original_trash_path: Path | None = None
        source_transfer_method = transfer_method
        completed_placement_recovery_pending = False
        imp_file = await _load_imported_file_for_processing(session, imp_file_id)
        if imp_file is None:
            continue
        current_job = await session.get(type(job), job_id)
        if current_job is None:
            raise ValueError("Import job disappeared during file processing")
        imp_file_name = imp_file.file_name
        imp_file_path = imp_file.file_path
        registration_library_root_id = None if in_place else target_library_root_id
        try:
            await raise_if_cancelled(session, job_id)
            recovery_candidate = None
            if (
                imp_file.matched_issue_id is None
                and imp_file.matched_issue_cv_id is None
                and (imp_file.diagnostics or {}).get("safety_exception")
            ):
                recovery_candidate = _resolve_import_file_issue_id(
                    imp_file,
                    cv_id_to_issue_id=cv_id_to_issue_id,
                    exact_number_to_issue_id=exact_number_to_issue_id,
                    number_to_issue_id=number_to_issue_id,
                )
            await refresh_recovery_source(
                session, current_job, item, imp_file, resolved_issue_id=recovery_candidate
            )
            if in_place and current_job.source_type == ImportSourceType.MYLAR3:
                registration_library_root_id = await revalidate_mylar_in_place_file_root(
                    session,
                    Path(imp_file.file_path),
                    dict(imp_file.source_signature or {}),
                )
            elif not in_place and revalidate_managed_sources:
                try:
                    await asyncio.to_thread(
                        _revalidate_managed_import_source,
                        Path(imp_file.file_path),
                        dict(imp_file.source_signature or {}),
                    )
                except ReferencedFileValidationError as exc:
                    can_reach_recovery = (
                        exc.reason == "source_missing"
                        and await has_completed_direct_move_placement_record(
                            session,
                            job_id=job_id,
                            imported_file_id=int(imp_file.id),
                            source_path=Path(imp_file.file_path),
                        )
                    )
                    if not can_reach_recovery:
                        raise
                    completed_placement_recovery_pending = True

            if in_place:
                source_scan_root = None
            elif current_job.source_type == ImportSourceType.FILESYSTEM:
                source_scan_root = Path(current_job.source_path)
            else:
                source_folder = str(item.source_folder or "").strip()
                source_scan_root = _mylar_managed_source_boundary(
                    Path(imp_file.file_path),
                    source_folder,
                )

            def _build_current_file_reporter(
                current_imp_file: ImportedFile,
                current_file_index: int,
                *,
                force_live_only: bool,
            ) -> Callable[[str, int, int, str], Awaitable[None]]:
                async def report_current_file(
                    stage: str,
                    current: int,
                    total: int,
                    unit: str,
                ) -> None:
                    if report_file_progress is None:
                        return
                    await report_file_progress(
                        imp_file=current_imp_file,
                        file_index=current_file_index,
                        total_files=total_importable_files,
                        stage=stage,
                        current=current,
                        total=total,
                        unit=unit,
                        live_only=force_live_only,
                    )

                return report_current_file

            force_live_file_progress = placeholder_progress_live_only or sqlite_reference_processing
            _report_current_file = _build_current_file_reporter(
                imp_file,
                file_index,
                force_live_only=force_live_file_progress,
            )

            if report_file_progress is not None:
                await report_file_progress(
                    imp_file=imp_file,
                    file_index=file_index,
                    total_files=total_importable_files,
                    stage="preparing",
                    current=0,
                    total=1,
                    unit="steps",
                    live_only=force_live_file_progress,
                )
            resolved_issue_id = _resolve_import_file_issue_id(
                imp_file,
                cv_id_to_issue_id=cv_id_to_issue_id,
                exact_number_to_issue_id=exact_number_to_issue_id,
                number_to_issue_id=number_to_issue_id,
            )
            if resolved_issue_id is None:
                imp_file.status = ImportedFileStatus.FAILED
                imp_file.error_message = "Could not resolve to a library issue"
                files_failed += 1
                await session.flush()
                await session.commit()
                placeholder_progress_live_only = False
                continue
            resolved_issue = await _load_issue_for_processing(session, resolved_issue_id)
            if resolved_issue is None:
                imp_file.status = ImportedFileStatus.FAILED
                imp_file.error_message = "Could not resolve to a library issue"
                files_failed += 1
                await session.flush()
                await session.commit()
                placeholder_progress_live_only = False
                continue

            if conflict := await mylar_placement_conflict(session, imp_file, resolved_issue):
                if not recorded_mylar_series(current_job, item):
                    raise ValidationError(conflict["rejection_reason"])
                # Use the same restricted Follow-up as a conflict proven during scanning.
                imp_file.status = ImportedFileStatus.NO_MATCH
                imp_file.matched_issue_id = imp_file.matched_issue_cv_id = None
                imp_file.match_method = imp_file.match_confidence = None
                imp_file.error_message = conflict["rejection_reason"]
                imp_file.diagnostics = {
                    **dict(imp_file.diagnostics or {}),
                    **conflict,
                    "conflict_stage": "placement",
                }
                set_review_file_selection(imp_file, False)
                await log_event(
                    session,
                    job_id,
                    "WARNING",
                    "import_file_metadata_conflict",
                    message=f"Mylar issue match changed before placement: {imp_file.file_name}",
                    imported_file_id=imp_file.id,
                    diagnostics=conflict,
                )
                await session.commit()
                placeholder_progress_live_only = False
                continue
            await revalidate_metron_import_target(session, imp_file, resolved_issue)
            if current_job.source_type == ImportSourceType.FILESYSTEM and (
                reason := await path_conflict(
                    session,
                    Path(imp_file.file_path),
                    resolved_issue.series_id,
                    resolved_issue.id,
                    file_evidence(imp_file),
                )
            ):
                raise ValidationError(reason)
            if mixed_conflict := mixed_comicvine_target_conflict(
                imp_file, resolved_issue.series, resolved_issue
            ):
                raise ValidationError(str(mixed_conflict["rejection_reason"]))
            if current_job.source_type == ImportSourceType.FILESYSTEM and (
                cv_conflict := local_comicvine_conflict(
                    file_metron_evidence(imp_file), resolved_issue.series, resolved_issue
                )
            ):
                raise ValidationError(cv_conflict["rejection_reason"])

            confidence = _MATCH_CONFIDENCE_MAP.get(
                imp_file.match_confidence or "", MatchConfidence.MEDIUM
            )

            library_adoption = await _load_verified_library_adoption(
                session,
                job=current_job,
                imported_file=imp_file,
                issue=resolved_issue,
            )

            if (
                library_adoption is None
                and skip_existing_enabled
                and resolved_issue.id in owned_issue_ids
            ):
                imp_file.status = ImportedFileStatus.SKIPPED
                await log_event(
                    session,
                    job.id,
                    "INFO",
                    "import_file_skipped_existing",
                    message=f"Skipped (issue already in library): {imp_file.file_name}",
                )
                await session.commit()
                placeholder_progress_live_only = False
                continue

            publication = await placement_publication(session, imp_file, resolved_issue)
            comicinfo_payload: dict[str, Any] | None = None
            metadata_review: dict[str, object] | None = None
            with session.no_autoflush:
                try:
                    prepared = await prepare_file(
                        session,
                        current_job,
                        imp_file,
                        progress_callback=_report_current_file if report_file_progress else None,
                    )
                except Exception as exc:
                    resource_block = classify_resource_safety_exception(exc)
                    if resource_block is None:
                        raise
                    await session.rollback()
                    persisted_file = await session.get(ImportedFile, imp_file_id)
                    if persisted_file is None:
                        raise
                    imp_file = persisted_file
                    reloaded_item = await session.get(type(item), item_id)
                    if reloaded_item is not None:
                        item = reloaded_item
                    diagnostics = dict(imp_file.diagnostics or {})
                    diagnostics["safety_block"] = resource_block.to_diagnostics()
                    imp_file.status = ImportedFileStatus.SAFETY_BLOCKED
                    imp_file.include_in_import = False
                    imp_file.error_message = resource_block.reason
                    imp_file.diagnostics = diagnostics
                    files_safety_blocked += 1
                    await log_event(
                        session,
                        job_id,
                        "WARNING",
                        "import_file_safety_blocked",
                        message=f"File needs safety review before retry: {imp_file_name}",
                        source_path=imp_file_path,
                        safety_kind=resource_block.kind,
                        error=resource_block.reason,
                    )
                    await session.commit()
                    placeholder_progress_live_only = False
                    continue
                effective_embedded_comicinfo = update_embedded_comicinfo_from_match and not bool(
                    getattr(prepared, "skip_embedded_comicinfo", False)
                )
                defer_paired_metadata = (
                    get_settings().metadata_paired_import_writer_enabled
                    and defer_comicinfo_enrichment
                    and effective_embedded_comicinfo
                    and move_to_library
                    and Path(prepared.registration_source).suffix.casefold() in {".cbz", ".zip"}
                )
                if defer_paired_metadata:
                    # Copy unchanged first; the owned background job reconciles both XML files.
                    effective_embedded_comicinfo = False
                preparation_warning = getattr(prepared, "preparation_warning", None)
                if preparation_warning:
                    await log_event(
                        session,
                        job_id,
                        "WARNING",
                        "import_file_normalization_skipped_for_safety",
                        message=preparation_warning,
                        source_path=imp_file.file_path,
                    )
                if prepared.converted:
                    if move_to_library and transfer_method == "move":
                        # The moved artifact is a disposable conversion workspace;
                        # Collection Import still preserves the original source.
                        source_transfer_method = "copy"
                    await log_event(
                        session,
                        job_id,
                        "DEBUG",
                        "import_file_converted_to_cbz",
                        message=f"Converted to CBZ: {Path(prepared.registration_source).name}",
                        source_path=str(prepared.original_source),
                        prepared_path=str(prepared.registration_source),
                        source_file_name=Path(prepared.original_source).name,
                        prepared_file_name=Path(prepared.registration_source).name,
                    )
                if effective_embedded_comicinfo and not completed_placement_recovery_pending:
                    prepared_source_path = Path(prepared.registration_source)
                    comicinfo_payload_cache_key = (resolved_issue.id, str(prepared_source_path))
                    comicinfo_payload = comicinfo_payload_cache.get(comicinfo_payload_cache_key)
                    if comicinfo_payload is None:
                        try:
                            comicinfo_payload = await _build_comicinfo_payload_with_progress(
                                session,
                                resolved_issue,
                                source_path=prepared_source_path,
                                build_comicinfo_payload=build_comicinfo_payload,
                                report_file_progress=report_file_progress,
                                imp_file=imp_file,
                                file_index=file_index,
                                total_files=total_importable_files,
                                defer_issue_enrichment=defer_comicinfo_enrichment,
                            )
                        except ImportPairReviewError as exc:
                            effective_embedded_comicinfo = False
                            metadata_review = {"error": exc.code, **exc.diagnostics()}
                        else:
                            comicinfo_payload_cache[comicinfo_payload_cache_key] = comicinfo_payload

                issue_status_before_registration = {
                    "issue_id": resolved_issue.id,
                    "status": resolved_issue.status.value,
                    "manual_skip": bool(resolved_issue.manual_skip),
                }
                registration_result = await register_file(
                    session,
                    Path(prepared.registration_source),
                    resolved_issue,
                    confidence,
                    move_to_library=move_to_library,
                    storage_mode=storage_mode,
                    expected_source_signature=(
                        dict(imp_file.source_signature) if in_place else None
                    ),
                    library_root_id=registration_library_root_id,
                    transfer_method=transfer_method,
                    normalize_to_cbz=False,
                    update_embedded_comicinfo_from_match=effective_embedded_comicinfo,
                    comicinfo_payload=comicinfo_payload,
                    loaded_issue=resolved_issue,
                    publication=publication,
                    ingest_policy=ingest_policy,
                    permission_policy=permission_policy,
                    transfer_progress_callback=(
                        _report_current_file if report_file_progress else None
                    ),
                    comicinfo_progress_callback=(
                        _report_current_file if report_file_progress else None
                    ),
                    recovery_imported_file_id=int(imp_file.id),
                    recovery_original_source_path=Path(imp_file.file_path),
                    replace_existing_library_file=library_adoption is not None,
                    replacement_trash_dir=None,
                    preserve_replaced_artifact=library_adoption is not None,
                    source_scan_root=source_scan_root,
                    strict_import_target=not in_place,
                )
            library_file, registration = _registration_outcome(registration_result)
            library_file.has_comicinfo = bool(
                library_file.has_comicinfo
                or imp_file.has_comicinfo
                or comicinfo_payload is not None
            )
            placed_destination_path = Path(library_file.file_path)
            placed_destination_signature = dict(library_file.source_signature or {})
            placed_storage_mode = library_file.storage_mode.value
            placed_series_folder_created = (
                bool(registration.series_folder_created) if registration is not None else False
            )
            placed_series_folder_path = (
                registration.series_folder_path
                if registration is not None
                else placed_destination_path.parent
            )
            placed_created_directory_paths = (
                registration.created_directory_paths if registration is not None else ()
            )
            placed_directory_ownership_boundary_path = (
                registration.directory_ownership_boundary_path if registration is not None else None
            )
            final_file_name = placed_destination_path.name
            if library_adoption is not None:
                # Do not discard a potentially sole intact copy if the source
                # changed or disappeared while conversion or transfer ran.
                placed_destination_signature = None
                await verify_adoption_source(
                    Path(imp_file.file_path),
                    library_adoption.source_signature,
                    library_adoption.checksum,
                )
                if (
                    not prepared.converted
                    and prepared.registration_source == prepared.original_source
                    and comicinfo_payload is None
                    and library_file.file_hash != library_adoption.checksum
                ):
                    raise ConfigurationError(
                        "Clean-library copy differs from the original. Review both files."
                    )
                placed_destination_signature = dict(library_file.source_signature or {})
                await _finish_library_adoption(
                    session, library_adoption, library_file, resolved_issue
                )
            if comicinfo_payload is not None:
                await log_event(
                    session,
                    job_id,
                    "DEBUG",
                    "import_file_comicinfo_updated",
                    message=f"ComicInfo.xml written: {final_file_name}",
                    source_path=imp_file.file_path,
                    destination_path=library_file.file_path,
                    destination_file_name=final_file_name,
                    library_file_id=library_file.id,
                    issue_id=resolved_issue.id,
                )
            if report_file_progress is not None:
                await report_file_progress(
                    imp_file=imp_file,
                    file_index=file_index,
                    total_files=total_importable_files,
                    stage="finalizing",
                    current=0,
                    total=4,
                    unit="steps",
                    live_only=True,
                )
            if report_file_progress is not None:
                await report_file_progress(
                    imp_file=imp_file,
                    file_index=file_index,
                    total_files=total_importable_files,
                    stage="finalizing",
                    current=1,
                    total=4,
                    unit="steps",
                    live_only=True,
                )
            imp_file.matched_issue_id = resolved_issue.id
            imp_file.library_file_id = library_file.id
            imp_file.status = ImportedFileStatus.IMPORTED
            comicinfo_enrichment_deferred = defer_paired_metadata or (
                bool(defer_comicinfo_enrichment)
                and comicinfo_payload is not None
                and resolved_issue.comicvine_id is not None
            )
            if comicinfo_enrichment_deferred or metadata_review:
                diagnostics = dict(imp_file.diagnostics or {})
                diagnostics[_COMICINFO_ENRICHMENT_DIAGNOSTIC_KEY] = {
                    **(
                        {
                            "status": "failed",
                            **metadata_review,
                        }
                        if metadata_review
                        else {
                            "status": "pending",
                            "reason": "deferred_during_import",
                            "queued_at": datetime.now(UTC).isoformat(),
                        }
                    ),
                    "issue_id": resolved_issue.id,
                    "issue_cv_id": resolved_issue.comicvine_id,
                    "library_file_id": library_file.id,
                    "artifact_path": library_file.file_path,
                }
                imp_file.diagnostics = diagnostics
                await log_event(
                    session,
                    job_id,
                    "WARNING" if metadata_review else "DEBUG",
                    "import_file_metadata_needs_review"
                    if metadata_review
                    else "import_file_comicinfo_enrichment_deferred",
                    message=(
                        f"Imported without changing embedded metadata: {final_file_name}"
                        if metadata_review
                        else f"Deferred full ComicInfo metadata refresh: {final_file_name}"
                    ),
                    source_path=imp_file.file_path,
                    destination_path=library_file.file_path,
                    library_file_id=library_file.id,
                    issue_id=resolved_issue.id,
                    issue_cv_id=resolved_issue.comicvine_id,
                )
            if report_file_progress is not None:
                await report_file_progress(
                    imp_file=imp_file,
                    file_index=file_index,
                    total_files=total_importable_files,
                    stage="finalizing",
                    current=2,
                    total=4,
                    unit="steps",
                    live_only=True,
                )
            placement_action = await record_action(
                session,
                current_job,
                phase="import",
                action_type="library_file_registered",
                payload={
                    "imported_file_id": imp_file.id,
                    "library_file_id": library_file.id,
                    "issue_status_before_registration": issue_status_before_registration,
                    "destination_path": library_file.file_path,
                    "destination_signature": dict(library_file.source_signature or {}),
                    "original_source_path": str(prepared.original_source),
                    "transfer_method": (
                        source_transfer_method if move_to_library else "leave_in_place"
                    ),
                    "storage_mode": placed_storage_mode,
                    "original_trash_path": (
                        str(original_trash_path) if original_trash_path is not None else ""
                    ),
                    "converted": prepared.converted,
                    "embedded_comicinfo_updated": comicinfo_payload is not None,
                    "embedded_comicinfo_enrichment_deferred": comicinfo_enrichment_deferred,
                    "created_series_folder": (
                        bool(registration.series_folder_created)
                        if registration is not None
                        else False
                    ),
                    "created_series_folder_path": (
                        str(registration.series_folder_path)
                        if registration is not None and registration.series_folder_path is not None
                        else ""
                    ),
                    "created_directory_paths": [
                        str(path) for path in placed_created_directory_paths
                    ],
                    "directory_ownership_boundary_path": (
                        str(placed_directory_ownership_boundary_path)
                        if placed_directory_ownership_boundary_path is not None
                        else None
                    ),
                    "permission_restores": _permission_restore_payload(
                        registration,
                        original_source=prepared.original_source,
                        transfer_method=(
                            source_transfer_method if move_to_library else "leave_in_place"
                        ),
                    ),
                    "adopted_reference": (
                        library_adoption.rollback_snapshot if library_adoption is not None else None
                    ),
                },
            )
            if (comicinfo_enrichment_deferred or metadata_review) and isinstance(
                placement_action.id, int
            ):
                diagnostics = dict(imp_file.diagnostics)
                diagnostics[_COMICINFO_ENRICHMENT_DIAGNOSTIC_KEY] = {
                    **diagnostics[_COMICINFO_ENRICHMENT_DIAGNOSTIC_KEY],
                    "action_id": placement_action.id,
                }
                imp_file.diagnostics = diagnostics

            await log_event(
                session,
                job_id,
                "DEBUG",
                "import_file_placed",
                message=f"File placed: {final_file_name}",
                source_path=imp_file.file_path,
                destination_path=library_file.file_path,
                destination_file_name=final_file_name,
                library_file_id=library_file.id,
                issue_id=resolved_issue.id,
            )
            # Make the imported file durable and release SQLite's writer slot
            # before removing potentially large conversion workspaces.
            await session.commit()
            placeholder_progress_live_only = False
            try:
                await asyncio.to_thread(cleanup_prepared_file, prepared)
            except Exception:
                logger.exception(
                    "import_file_post_commit_workspace_cleanup_failed",
                    file_path=imp_file_path,
                    destination_path=library_file.file_path,
                )
            if report_file_progress is not None:
                try:
                    await report_file_progress(
                        imp_file=imp_file,
                        file_index=file_index,
                        total_files=total_importable_files,
                        stage="finalizing",
                        current=3,
                        total=4,
                        unit="steps",
                        live_only=True,
                    )
                except Exception:
                    logger.exception(
                        "import_file_post_commit_progress_failed",
                        file_path=imp_file_path,
                        progress_current=3,
                    )
            owned_issue_ids.add(resolved_issue.id)
            files_imported += 1
            if report_file_progress is not None:
                # Emit the terminal file-progress checkpoint only after the
                # import-row/library-file transaction commits. Persisting this
                # event through the dedicated progress session while the main
                # session still holds uncommitted writes can deadlock SQLite.
                try:
                    await report_file_progress(
                        imp_file=imp_file,
                        file_index=file_index,
                        total_files=total_importable_files,
                        stage="finalizing",
                        current=4,
                        total=4,
                        unit="steps",
                    )
                except Exception:
                    logger.exception(
                        "import_file_post_commit_progress_failed",
                        file_path=imp_file_path,
                        progress_current=4,
                    )

        except (JobPausedError, JobCancelledError):
            if prepared is not None:
                await asyncio.to_thread(cleanup_prepared_file, prepared)
            raise
        except Exception as exc:
            if prepared is not None:
                await asyncio.to_thread(cleanup_prepared_file, prepared)
            await session.rollback()
            placeholder_progress_live_only = False
            if (
                sqlite_reference_processing
                and isinstance(exc, OperationalError)
                and is_sqlite_locked_error(exc)
            ):
                if _file_ids_override is not None:
                    raise
                raise JobPausedError(
                    "Import paused because the database is busy. Confirmed matches "
                    "are preserved; resume the import when database activity settles."
                ) from exc
            destination_preserved_for_review = False
            try:
                destination_preserved_for_review = await asyncio.to_thread(
                    _cleanup_failed_library_artifact,
                    destination_path=placed_destination_path,
                    original_source=prepared.original_source if prepared is not None else None,
                    original_trash_path=original_trash_path,
                    transfer_method=source_transfer_method,
                    storage_mode=placed_storage_mode,
                    created_series_folder=placed_series_folder_created,
                    created_series_folder_path=placed_series_folder_path,
                    expected_destination_signature=placed_destination_signature,
                    created_directory_paths=placed_created_directory_paths,
                    directory_ownership_boundary_path=(placed_directory_ownership_boundary_path),
                )
            except Exception:
                logger.exception(
                    "import_file_failed_cleanup_error",
                    file_path=imp_file_path,
                    destination_path=(
                        str(placed_destination_path)
                        if placed_destination_path is not None
                        else None
                    ),
                )
            persisted_file = await session.get(ImportedFile, imp_file_id)
            if persisted_file is None:
                raise
            imp_file = persisted_file
            reloaded_item = await session.get(type(item), item_id)
            if reloaded_item is not None:
                item = reloaded_item
            if destination_preserved_for_review:
                diagnostics = dict(imp_file.diagnostics or {})
                diagnostics["destination_preservation"] = {
                    "kind": "destination_preserved_for_review",
                    "code": "destination_changed_after_placement",
                    "retryable": False,
                    "overrideable": False,
                }
                imp_file.diagnostics = diagnostics
            logger.debug(
                "import_file_failed",
                file_path=imp_file_path,
                error=str(exc),
            )
            if isinstance(exc, ImportDestinationValidationError):
                diagnostics = dict(imp_file.diagnostics or {})
                diagnostics["destination_review"] = {
                    "kind": "managed_destination_review",
                    "code": exc.reason,
                    "reason": (
                        "The planned managed-library destination is not a new, disjoint path. "
                        "Review the existing artifact or choose another destination."
                    ),
                    "retryable": False,
                    "overrideable": False,
                }
                imp_file.status = ImportedFileStatus.FAILED
                imp_file.include_in_import = False
                imp_file.error_message = str(exc)
                imp_file.diagnostics = diagnostics
                files_failed += 1
                await log_event(
                    session,
                    job_id,
                    "WARNING",
                    "import_file_destination_review_required",
                    message=f"Managed destination needs review: {imp_file_name}",
                    source_path=imp_file_path,
                    reason=exc.reason,
                )
                await session.commit()
                continue
            if isinstance(exc, ReferencedFileValidationError):
                diagnostics = dict(imp_file.diagnostics or {})
                previous_block = diagnostics.get("source_revalidation")
                diagnostics["source_revalidation"] = build_import_safety_diagnostics(
                    str(exc),
                    kind="source_revalidation",
                    code=exc.reason,
                    source="source_revalidation",
                    overrideable_hint=False,
                )
                if isinstance(previous_block, dict) and previous_block.get("code") == exc.reason:
                    diagnostics["source_revalidation"].update(previous_block)
                imp_file.status = ImportedFileStatus.FAILED
                imp_file.include_in_import = False
                imp_file.error_message = str(exc)
                imp_file.diagnostics = diagnostics
                files_failed += 1
                await log_event(
                    session,
                    job_id,
                    "WARNING",
                    "import_file_source_revalidation_failed",
                    message=f"Source validation requires review: {imp_file_name}",
                    source_path=imp_file_path,
                    reason=exc.reason,
                )
                await session.commit()
                continue

            resource_block = classify_resource_safety_exception(exc)
            if resource_block is not None:
                diagnostics = dict(imp_file.diagnostics or {})
                diagnostics["safety_block"] = resource_block.to_diagnostics()
                imp_file.status = ImportedFileStatus.SAFETY_BLOCKED
                imp_file.include_in_import = False
                imp_file.error_message = resource_block.reason
                imp_file.diagnostics = diagnostics
                files_safety_blocked += 1
                await log_event(
                    session,
                    job_id,
                    "WARNING",
                    "import_file_safety_blocked",
                    message=f"File needs safety review before retry: {imp_file_name}",
                    source_path=imp_file_path,
                    safety_kind=resource_block.kind,
                    error=resource_block.reason,
                )
                await session.commit()
                continue

            imp_file.status = ImportedFileStatus.FAILED
            imp_file.error_message = str(exc)
            files_failed += 1

            await log_event(
                session,
                job_id,
                "DEBUG",
                "import_file_place_failed",
                message=f"File placement failed: {imp_file_name}",
                source_path=imp_file_path,
                error=str(exc),
            )
            await session.commit()

    if _update_item_counters:
        item.files_imported = files_imported
        item.files_failed = files_failed
        diagnostics = dict(item.diagnostics or {})
        if files_safety_blocked:
            diagnostics["safety_blocked_files"] = files_safety_blocked
        else:
            diagnostics.pop("safety_blocked_files", None)
        item.diagnostics = diagnostics
        await session.flush()

    return files_imported, files_failed


async def _load_owned_issue_ids(
    session: AsyncSession,
    issue_ids: set[int],
) -> set[int]:
    if not issue_ids:
        return set()

    owned_result = await session.execute(
        sa_select(LibraryFile.issue_id).where(LibraryFile.issue_id.in_(issue_ids))
    )
    return {issue_id for issue_id in owned_result.scalars().all() if issue_id is not None}
