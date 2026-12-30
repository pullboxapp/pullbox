"""Safe, previewed recovery actions for completed collection imports."""

from __future__ import annotations

import asyncio
import enum
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from hashlib import sha256
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from uuid import uuid4

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import and_, case, exists, func, or_, select, true, update
from sqlalchemy.orm import aliased

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.exceptions import NotFoundError, ValidationError
from pullbox.core.filesystem_policy import resolve_preview_source
from pullbox.core.issue_numbers import parse_issue_number_text
from pullbox.core.name_matcher import NameMatcher
from pullbox.core.release_parser import parse_release_title
from pullbox.core.story_arc_ordering import extract_story_arc_order_prefix
from pullbox.models.audit_log import AuditEventType
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportJob,
    ImportJobLog,
    ImportJobStatus,
    ImportSeriesStatus,
)
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.library import LibraryFile, LibraryFileStorageMode
from pullbox.models.series import Series
from pullbox.services.audit_service import AuditService
from pullbox.services.import_counters import recompute_file_counters, recompute_series_counters
from pullbox.services.import_deferred_recovery import (
    load_empty_stale_series,
    refresh_recovered_groups,
)
from pullbox.services.import_known_series_recovery import load_known_series_recovery
from pullbox.services.import_review_actions import apply_safety_allow_once_to_file
from pullbox.services.import_review_recheck import (
    _retry_source_roots,
    retryable_failed_source_filters,
)
from pullbox.services.import_safety_diagnostics import ImportSafetyCategory
from pullbox.services.import_story_arc_resolution import (
    refresh_story_arc_entries_for_import_files,
)
from pullbox.services.import_terminal_recovery import allows_terminal_import_recovery

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.import_known_series_recovery import KnownSeriesRecovery


_PREVIEW_TOKEN_SALT: Final = "completed-import-cleanup-v1"
_PREVIEW_TOKEN_MAX_AGE_SECONDS: Final = 15 * 60
_PREVIEW_TOKEN_VERSION: Final = 1
_PAGE_SIZE: Final = 500
_EXAMPLE_LIMIT: Final = 3


class CompletedImportCleanupAction(enum.StrEnum):
    """Supported completed-import cleanup operations."""

    DISMISS_MISSING_REFERENCES = "dismiss_missing_references"
    SKIP_PROBABLE_COVERS = "skip_probable_covers"
    SKIP_UNUSABLE_FILES = "skip_unusable_files"
    ALLOW_OVERSIZED_FILES = "allow_oversized_files"
    RETRY_SOURCE_INSPECTION = "retry_source_inspection"
    NORMALIZE_ALREADY_OWNED = "normalize_already_owned"
    ACCEPT_RECOMMENDED_CONFLICTS = "accept_recommended_conflicts"
    RESOLVE_MIXED_FOLDER_FILES = "resolve_mixed_folder_files"
    RECOVER_KNOWN_SERIES = "recover_known_series"
    RECHECK_DEFERRED_FILES = "recheck_deferred_files"


@dataclass(frozen=True, slots=True)
class CompletedImportCleanupSnapshot:
    """Exact identity summary for one previewed cleanup scope."""

    affected_count: int
    affected_file_count: int
    min_file_id: int | None
    max_file_id: int | None
    max_updated_at: str | None
    scope_digest: str


@dataclass(frozen=True, slots=True)
class CompletedImportCleanupPreview:
    """User-facing bounded preview of a completed-import cleanup action."""

    job_id: int
    action: CompletedImportCleanupAction
    affected_count: int
    affected_file_count: int
    item_unit: str
    examples: tuple[str, ...]
    preview_token: str


@dataclass(frozen=True, slots=True)
class CompletedImportCleanupResult:
    """Outcome of a completed-import cleanup action."""

    job_id: int
    action: CompletedImportCleanupAction
    affected_count: int
    affected_file_count: int
    requires_import_retry: bool
    retry_file_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class CompletedImportCleanupFilePage:
    """One bounded page of files in an actionable recovery scope."""

    items: tuple[ImportedFile, ...]
    total: int
    page: int
    page_size: int
    total_pages: int


@dataclass(frozen=True, slots=True)
class CompletedImportCleanupSummary:
    """Counts and examples for one results-page recovery card."""

    affected_count: int
    affected_file_count: int
    examples: tuple[str, ...]
    unavailable_count: int = 0
    unavailable_examples: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _MixedFolderResolution:
    """One exact, source-preserving mixed-folder ownership correction."""

    file_id: int
    source_import_series_id: int
    source_import_series_name: str
    target_series_id: int
    target_series_title: str
    target_issue_id: int
    target_issue_cv_id: int | None
    target_issue_number: float
    target_issue_number_text: str
    target_library_file_id: int | None
    source_library_file_id: int | None
    source_issue_id: int | None
    source_library_updated_at: str | None
    evidence_source: str
    source_series_name: str
    source_updated_at: str


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt=_PREVIEW_TOKEN_SALT)


def _category_expression() -> Any:
    return ImportedFile.diagnostics["safety_block"]["category"].as_string()


def _overrideable_expression() -> Any:
    return ImportedFile.diagnostics["safety_block"]["overrideable"].as_boolean()


def _source_revalidation_category_expression() -> Any:
    return ImportedFile.diagnostics["source_revalidation"]["category"].as_string()


def _safety_filter(*categories: ImportSafetyCategory) -> Any:
    return _category_expression().in_([category.value for category in categories])


def _candidate_conflict_groups(job_id: int) -> Any:
    """Groups with exactly one high-confidence preferred candidate."""
    candidate = aliased(ImportedFile)
    return (
        select(candidate.conflict_group_id)
        .where(
            candidate.import_job_id == job_id,
            candidate.status == ImportedFileStatus.CONFLICT,
            candidate.conflict_group_id.is_not(None),
            ~exists().where(LibraryFile.issue_id == candidate.matched_issue_id),
        )
        .group_by(candidate.conflict_group_id)
        .having(func.sum(case((candidate.is_preferred.is_(True), 1), else_=0)) == 1)
        .having(
            func.sum(
                case(
                    (
                        candidate.is_preferred.is_(True) & (candidate.match_confidence == "high"),
                        1,
                    ),
                    else_=0,
                )
            )
            == 1
        )
    )


def _fully_recoverable_conflict_series(job_id: int) -> Any:
    """Series whose remaining conflicts are all safe recommended groups."""
    conflict = aliased(ImportedFile)
    candidate_groups = _candidate_conflict_groups(job_id)
    return (
        select(conflict.import_series_id)
        .where(
            conflict.import_job_id == job_id,
            conflict.status == ImportedFileStatus.CONFLICT,
        )
        .group_by(conflict.import_series_id)
        .having(
            func.sum(
                case(
                    (
                        or_(
                            conflict.conflict_group_id.is_(None),
                            ~conflict.conflict_group_id.in_(candidate_groups),
                        ),
                        1,
                    ),
                    else_=0,
                )
            )
            == 0
        )
    )


def _eligible_conflict_groups(job_id: int) -> Any:
    """Recommended groups that can be resumed without stranding sibling conflicts."""
    candidate = aliased(ImportedFile)
    return (
        select(candidate.conflict_group_id)
        .where(
            candidate.import_job_id == job_id,
            candidate.status == ImportedFileStatus.CONFLICT,
            candidate.conflict_group_id.in_(_candidate_conflict_groups(job_id)),
            candidate.import_series_id.in_(_fully_recoverable_conflict_series(job_id)),
        )
        .distinct()
    )


def _file_filters(job_id: int, action: CompletedImportCleanupAction) -> tuple[Any, ...]:
    filters: list[Any] = [ImportedFile.import_job_id == job_id]
    if action is CompletedImportCleanupAction.RECHECK_DEFERRED_FILES:
        from pullbox.services.import_pending_recovery import pending_file_ids
        from pullbox.services.import_reference_recovery import reference_candidate_ids

        filters.append(
            or_(
                ImportedFile.status == ImportedFileStatus.NO_MATCH,
                ImportedFile.id.in_(reference_candidate_ids(job_id)),
                ImportedFile.id.in_(pending_file_ids(job_id)),
            )
        )
    elif action is CompletedImportCleanupAction.DISMISS_MISSING_REFERENCES:
        filters.append(
            or_(
                and_(
                    ImportedFile.status == ImportedFileStatus.SAFETY_BLOCKED,
                    _safety_filter(ImportSafetyCategory.SOURCE_MISSING),
                ),
                and_(
                    ImportedFile.status == ImportedFileStatus.FAILED,
                    _source_revalidation_category_expression()
                    == ImportSafetyCategory.SOURCE_MISSING.value,
                ),
            )
        )
    elif action is CompletedImportCleanupAction.SKIP_PROBABLE_COVERS:
        filters.extend(
            [
                ImportedFile.status == ImportedFileStatus.SAFETY_BLOCKED,
                _safety_filter(ImportSafetyCategory.SINGLE_PAGE_COMIC),
            ]
        )
    elif action is CompletedImportCleanupAction.SKIP_UNUSABLE_FILES:
        unusable_categories = (
            ImportSafetyCategory.ZERO_BYTE,
            ImportSafetyCategory.ARCHIVE_NO_PAGES,
            ImportSafetyCategory.UNSUPPORTED_FILE_TYPE,
        )
        filters.append(
            or_(
                and_(
                    ImportedFile.status == ImportedFileStatus.SAFETY_BLOCKED,
                    _safety_filter(*unusable_categories),
                ),
                and_(
                    ImportedFile.status == ImportedFileStatus.FAILED,
                    _source_revalidation_category_expression().in_(
                        [category.value for category in unusable_categories]
                    ),
                ),
            )
        )
    elif action is CompletedImportCleanupAction.ALLOW_OVERSIZED_FILES:
        filters.append(
            or_(
                and_(
                    ImportedFile.status == ImportedFileStatus.SAFETY_BLOCKED,
                    _safety_filter(ImportSafetyCategory.DECOMPRESSION_SIZE_LIMIT),
                    _overrideable_expression().is_(True),
                ),
                and_(
                    ImportedFile.status == ImportedFileStatus.FAILED,
                    ImportedFile.diagnostics["safety_block"].as_string().is_(None),
                    _source_revalidation_category_expression()
                    == ImportSafetyCategory.DECOMPRESSION_SIZE_LIMIT.value,
                    ImportedFile.diagnostics["source_revalidation"]["overrideable"]
                    .as_boolean()
                    .is_(True),
                ),
            )
        )
    elif action is CompletedImportCleanupAction.RETRY_SOURCE_INSPECTION:
        retryable_categories = [
            category.value
            for category in (
                ImportSafetyCategory.PERMISSION_UNREADABLE,
                ImportSafetyCategory.ARCHIVE_INSPECTION_FAILED,
                ImportSafetyCategory.SOURCE_CHANGED,
            )
        ]
        filters.append(
            or_(
                and_(
                    ImportedFile.status == ImportedFileStatus.SAFETY_BLOCKED,
                    _category_expression().in_(retryable_categories),
                ),
                and_(*retryable_failed_source_filters(job_id)),
            )
        )
    elif action is CompletedImportCleanupAction.NORMALIZE_ALREADY_OWNED:
        filters.extend(
            [
                ImportedFile.status == ImportedFileStatus.CONFLICT,
                ImportedFile.matched_issue_id.is_not(None),
                exists().where(LibraryFile.issue_id == ImportedFile.matched_issue_id),
            ]
        )
    elif action is CompletedImportCleanupAction.ACCEPT_RECOMMENDED_CONFLICTS:
        filters.extend(
            [
                ImportedFile.status == ImportedFileStatus.CONFLICT,
                ImportedFile.conflict_group_id.in_(_eligible_conflict_groups(job_id)),
            ]
        )
    elif action is CompletedImportCleanupAction.RESOLVE_MIXED_FOLDER_FILES:
        filters.append(
            ImportedFile.status.in_((ImportedFileStatus.NO_MATCH, ImportedFileStatus.IMPORTED))
        )
    else:  # pragma: no cover - exhaustive enum guard
        raise ValidationError("Unsupported completed-import cleanup action.")
    return tuple(filters)


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _safe_int(value: object) -> int | None:
    if not isinstance(value, str | bytes | bytearray | int | float):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _mixed_folder_source_identity(
    imported_file: ImportedFile,
) -> tuple[str, str | float | int, int | None, int | None, str] | None:
    """Return only embedded or sidecar identity strong enough for bulk correction."""
    diagnostics = _mapping(imported_file.diagnostics)
    signals = _mapping(diagnostics.get("metadata_signals"))
    series_signal = str(signals.get("series_name") or "")
    issue_signal = str(signals.get("issue_number") or "")
    trusted_signals = {"comicinfo", "sidecar"}
    source_metadata = _mapping(diagnostics.get("source_metadata"))
    comicinfo = _mapping(source_metadata.get("comicinfo"))
    if series_signal in trusted_signals and issue_signal in trusted_signals:
        if series_signal == "comicinfo":
            source_series_name = str(comicinfo.get("series") or "").strip()
        else:
            source_series_name = str(imported_file.parsed_series or "").strip()
        if issue_signal == "comicinfo":
            source_issue_number = comicinfo.get("number")
        else:
            source_issue_number = (
                imported_file.issue_number_raw or imported_file.parsed_issue_number
            )
        if not source_series_name or not isinstance(source_issue_number, str | float | int):
            return None

        trusted_series_cv_id = (
            _safe_int(diagnostics.get("comicvine_series_id"))
            if str(signals.get("comicvine_series_id") or "") in trusted_signals
            else None
        )
        trusted_issue_cv_id = (
            imported_file.comicvine_issue_id
            if str(signals.get("comicvine_issue_id") or "") in trusted_signals
            else None
        )
        return (
            source_series_name,
            source_issue_number,
            trusted_series_cv_id,
            trusted_issue_cv_id,
            series_signal,
        )

    # Filename evidence may propose a review correction only when no trusted
    # issue identity would be overridden. The later local lookup still requires
    # a unique exact title-and-issue target before this becomes actionable.
    if (
        imported_file.comicvine_issue_id is not None
        and str(signals.get("comicvine_issue_id") or "") in trusted_signals
    ):
        return None
    identity_conflicts = source_metadata.get("identity_conflicts")
    if isinstance(identity_conflicts, list) and identity_conflicts:
        return None

    file_name = imported_file.file_name
    order_prefix = extract_story_arc_order_prefix(file_name)
    if order_prefix is not None:
        file_name = order_prefix.residual_file_name
    file_name = re.sub(r"\s*\(converted\)\s*", " ", file_name, flags=re.IGNORECASE)
    parsed = parse_release_title(file_name)
    if (
        parsed is None
        or parsed.is_pack
        or parsed.issue_type is not IssueType.ISSUE
        or not parsed.series_name
        or parsed.issue_number is None
    ):
        return None
    return (
        parsed.series_name,
        parsed.issue_number_text or parsed.issue_number,
        None,
        None,
        "filename_parse",
    )


async def _load_mixed_folder_resolutions(
    session: AsyncSession,
    job_id: int,
    *,
    file_ids: list[int] | None = None,
) -> tuple[_MixedFolderResolution, ...]:
    """Resolve exact local targets without provider calls or source-file access."""
    series_signal = ImportedFile.diagnostics["metadata_signals"]["series_name"].as_string()
    issue_signal = ImportedFile.diagnostics["metadata_signals"]["issue_number"].as_string()
    source_title_expression = case(
        (
            series_signal == "comicinfo",
            ImportedFile.diagnostics["source_metadata"]["comicinfo"]["series"].as_string(),
        ),
        else_=ImportedFile.parsed_series,
    )
    trusted_identity_filter = and_(
        series_signal.in_(("comicinfo", "sidecar")),
        issue_signal.in_(("comicinfo", "sidecar")),
        func.lower(func.trim(source_title_expression))
        != func.lower(
            func.trim(
                func.coalesce(
                    func.nullif(ImportedSeries.cv_title, ""), ImportedSeries.raw_series_name
                )
            )
        ),
    )
    filename_review_filter = and_(
        ImportedSeries.files_no_match > 0,
        or_(
            issue_signal == "release_title",
            ImportedFile.diagnostics["conflict_type"].as_string()
            == "corroborated_file_series_mismatch",
        ),
    )
    source_rows = (
        await session.execute(
            select(ImportedFile, ImportedSeries, LibraryFile)
            .join(ImportedSeries, ImportedSeries.id == ImportedFile.import_series_id)
            .outerjoin(LibraryFile, LibraryFile.id == ImportedFile.library_file_id)
            .where(
                ImportedFile.import_job_id == job_id,
                ImportedFile.status.in_((ImportedFileStatus.NO_MATCH, ImportedFileStatus.IMPORTED)),
                or_(trusted_identity_filter, filename_review_filter),
                ImportedFile.id.in_(file_ids) if file_ids is not None else true(),
            )
            .order_by(ImportedFile.id)
        )
    ).all()
    if not source_rows:
        return ()

    current_library_by_file_id: dict[int, LibraryFile] = {}
    for imported_file, _imported_series, library_file in source_rows:
        if (
            imported_file.status is ImportedFileStatus.IMPORTED
            and library_file is not None
            and library_file.storage_mode is LibraryFileStorageMode.REFERENCED
            and library_file.file_path == imported_file.file_path
            and library_file.issue_id == imported_file.matched_issue_id
        ):
            current_library_by_file_id[int(imported_file.id)] = library_file

    source_candidates: list[
        tuple[ImportedFile, ImportedSeries, str, str, int | None, int | None, str]
    ] = []
    normalized_titles: set[str] = set()
    trusted_series_cv_ids: set[int] = set()
    for imported_file, imported_series, _library_file in source_rows:
        if (
            imported_file.status is ImportedFileStatus.IMPORTED
            and int(imported_file.id) not in current_library_by_file_id
        ):
            continue
        identity = _mixed_folder_source_identity(imported_file)
        if identity is None:
            continue
        source_title, raw_number, series_cv_id, issue_cv_id, evidence_source = identity
        normalized_source_title = NameMatcher.normalize(source_title)
        parent_title = imported_series.cv_title or imported_series.raw_series_name
        if not normalized_source_title or normalized_source_title == NameMatcher.normalize(
            parent_title
        ):
            continue
        try:
            _numeric_number, exact_number = parse_issue_number_text(raw_number)
        except ValueError:
            continue
        source_candidates.append(
            (
                imported_file,
                imported_series,
                source_title,
                exact_number,
                series_cv_id,
                issue_cv_id,
                evidence_source,
            )
        )
        normalized_titles.add(normalized_source_title)
        if series_cv_id is not None:
            trusted_series_cv_ids.add(series_cv_id)
    if not source_candidates:
        return ()

    series_by_cv_id: dict[int, Series] = {}
    series_by_title: dict[str, list[Series]] = {}
    series_stream = await session.stream_scalars(
        select(Series).order_by(Series.id).execution_options(yield_per=1_000)
    )
    try:
        async for series in series_stream:
            if (
                series.comicvine_id is not None
                and int(series.comicvine_id) in trusted_series_cv_ids
            ):
                series_by_cv_id[int(series.comicvine_id)] = series
            normalized = NameMatcher.normalize(series.title)
            if normalized in normalized_titles:
                series_by_title.setdefault(normalized, []).append(series)
    finally:
        await series_stream.close()

    candidate_targets: list[
        tuple[ImportedFile, ImportedSeries, str, str, str, tuple[Series, ...], int | None]
    ] = []
    target_series_ids: set[int] = set()
    for (
        imported_file,
        imported_series,
        source_title,
        exact_number,
        series_cv_id,
        issue_cv_id,
        evidence_source,
    ) in source_candidates:
        target_series = series_by_cv_id.get(series_cv_id) if series_cv_id is not None else None
        target_series_options = (
            (target_series,)
            if target_series is not None
            else tuple(series_by_title.get(NameMatcher.normalize(source_title), []))
        )
        if not target_series_options:
            continue
        target_series_options = tuple(
            series for series in target_series_options if imported_series.series_id != series.id
        )
        if not target_series_options:
            continue
        candidate_targets.append(
            (
                imported_file,
                imported_series,
                source_title,
                exact_number,
                evidence_source,
                target_series_options,
                issue_cv_id,
            )
        )
        target_series_ids.update(int(series.id) for series in target_series_options)
    if not candidate_targets:
        return ()

    target_issues = [
        issue
        for ids in batched(sorted(target_series_ids), 400)
        for issue in (await session.scalars(select(Issue).where(Issue.series_id.in_(ids)))).all()
    ]
    issues_by_cv_id = {
        int(issue.comicvine_id): issue for issue in target_issues if issue.comicvine_id is not None
    }
    target_series_by_id = {
        int(series.id): series
        for _file, _parent, _title, _number, _source, options, _issue_id in candidate_targets
        for series in options
    }
    issues_by_number: dict[tuple[int, str], list[Issue]] = {}
    for issue in target_issues:
        issues_by_number.setdefault(
            (int(issue.series_id), issue.effective_issue_number_text), []
        ).append(issue)

    resolved_targets: list[tuple[ImportedFile, ImportedSeries, str, str, Series, Issue]] = []
    for (
        imported_file,
        imported_series,
        source_title,
        exact_number,
        evidence_source,
        target_series_options,
        issue_cv_id,
    ) in candidate_targets:
        target_series_option_ids = {int(series.id) for series in target_series_options}
        target_issue: Issue | None = (
            issues_by_cv_id.get(issue_cv_id) if issue_cv_id is not None else None
        )
        if target_issue is not None and target_issue.series_id not in target_series_option_ids:
            target_issue = None
        if target_issue is None:
            number_matches = [
                issue
                for series_id in target_series_option_ids
                for issue in issues_by_number.get((series_id, exact_number), [])
            ]
            if len(number_matches) != 1:
                continue
            target_issue = number_matches[0]
        target_series = target_series_by_id.get(int(target_issue.series_id))
        if target_series is None:
            continue
        resolved_targets.append(
            (
                imported_file,
                imported_series,
                source_title,
                evidence_source,
                target_series,
                target_issue,
            )
        )
    if not resolved_targets:
        return ()

    target_issue_ids = {int(item[5].id) for item in resolved_targets}
    owned_files_by_issue_id: dict[int, list[int]] = {}
    for ids in batched(sorted(target_issue_ids), 400):
        for library_file in (
            await session.scalars(select(LibraryFile).where(LibraryFile.issue_id.in_(ids)))
        ).all():
            if library_file.issue_id is not None:
                owned_files_by_issue_id.setdefault(int(library_file.issue_id), []).append(
                    int(library_file.id)
                )
    files_by_target_issue: dict[int, list[int]] = {}
    for imported_file, _series, _title, _source, _target_series, issue in resolved_targets:
        files_by_target_issue.setdefault(int(issue.id), []).append(int(imported_file.id))

    resolutions: list[_MixedFolderResolution] = []
    for (
        imported_file,
        imported_series,
        source_title,
        evidence_source,
        target_series,
        issue,
    ) in resolved_targets:
        existing_library_file_ids = owned_files_by_issue_id.get(int(issue.id), [])
        if len(existing_library_file_ids) > 1:
            continue
        library_file_id = existing_library_file_ids[0] if existing_library_file_ids else None
        if library_file_id is None and len(files_by_target_issue[int(issue.id)]) != 1:
            continue
        current_library_file = current_library_by_file_id.get(int(imported_file.id))
        resolutions.append(
            _MixedFolderResolution(
                file_id=int(imported_file.id),
                source_import_series_id=int(imported_series.id),
                source_import_series_name=imported_series.raw_series_name,
                target_series_id=int(target_series.id),
                target_series_title=target_series.title,
                target_issue_id=int(issue.id),
                target_issue_cv_id=(
                    int(issue.comicvine_id) if issue.comicvine_id is not None else None
                ),
                target_issue_number=float(issue.issue_number),
                target_issue_number_text=issue.effective_issue_number_text,
                target_library_file_id=library_file_id,
                source_library_file_id=(
                    int(current_library_file.id) if current_library_file is not None else None
                ),
                source_issue_id=(
                    int(current_library_file.issue_id)
                    if current_library_file is not None
                    and current_library_file.issue_id is not None
                    else None
                ),
                source_library_updated_at=(
                    current_library_file.updated_at.isoformat(timespec="microseconds")
                    if current_library_file is not None
                    else None
                ),
                evidence_source=evidence_source,
                source_series_name=source_title,
                source_updated_at=imported_file.updated_at.isoformat(timespec="microseconds"),
            )
        )
    return tuple(resolutions)


async def _load_completed_job(session: AsyncSession, job_id: int) -> ImportJob:
    job = await session.get(ImportJob, job_id, populate_existing=True)
    if job is None:
        raise NotFoundError("ImportJob", job_id)
    if not allows_terminal_import_recovery(job):
        raise ValidationError(
            "Job must have a COMPLETED canonical import with no pending control or rollback "
            "work for recovery cleanup"
        )
    return job


def _safe_example_name(value: str) -> str:
    normalized = value.replace("\\", "/").rstrip("/")
    leaf = normalized.rsplit("/", maxsplit=1)[-1]
    safe_leaf = "".join(character for character in leaf if character >= " " and character != "\x7f")
    return (safe_leaf or "File")[:200]


@dataclass(frozen=True, slots=True)
class _DeferredScope:
    snapshot: CompletedImportCleanupSnapshot
    representatives: dict[int, str]
    unavailable_count: int
    unavailable_examples: tuple[str, ...]
    selected: dict[str, str]


def _source_stamp(path: str, roots: list[Path]) -> str | None:
    """Probe only files under the import's original approved roots, without opening comics."""
    source = Path(path)
    if not source.is_absolute() or not any(source.is_relative_to(root) for root in roots):
        return None
    try:
        resolved = resolve_preview_source(source)
        if (
            source.is_symlink()
            or not resolved.is_file()
            or not any(resolved.is_relative_to(root) for root in roots)
        ):
            return None
        stat = resolved.stat()
    except (OSError, ValueError, RuntimeError):
        return None
    return f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}"


def _source_stamps(paths: set[str], roots: list[Path]) -> dict[str, str | None]:
    return {path: _source_stamp(path, roots) for path in paths}


async def _deferred_scope(session: AsyncSession, job_id: int) -> _DeferredScope:
    """Use the same physical file scope for counts, browsing, preview and confirmation."""
    job = await session.get(ImportJob, job_id)
    if job is None:
        raise NotFoundError("ImportJob", job_id)
    filters = _file_filters(job_id, CompletedImportCleanupAction.RECHECK_DEFERRED_FILES)
    grouped: dict[str, tuple[int, str]] = {}
    unavailable: dict[str, str] = {}
    selected: dict[str, str] = {}
    digest = sha256()
    cursor = 0
    while True:
        rows = (
            await session.execute(
                select(
                    ImportedFile.id,
                    ImportedFile.file_path,
                    ImportedFile.file_name,
                    ImportedFile.updated_at,
                    ImportedFile.status,
                )
                .where(*filters, ImportedFile.id > cursor)
                .order_by(ImportedFile.id)
                .limit(_PAGE_SIZE)
            )
        ).all()
        if not rows:
            break
        cursor = rows[-1].id
        roots = await _retry_source_roots(session, job, file_ids=[row.id for row in rows])
        paths = {row.file_path for row in rows}
        stamps = await asyncio.to_thread(_source_stamps, paths, roots)
        for row in rows:
            stamp = stamps[row.file_path]
            if not stamp:
                unavailable[row.file_path] = _safe_example_name(row.file_name)
                continue
            grouped.setdefault(row.file_path, (row.id, _safe_example_name(row.file_name)))
            selected[str(row.id)] = row.updated_at.isoformat()
            digest.update(f"{row.id}|{row.status}|{row.updated_at}|{stamp}\n".encode())
    stale = await load_empty_stale_series(session, job_id)
    for series in stale:
        digest.update(f"series|{series.id}|{series.updated_at}\n".encode())
    ids = [int(key) for key in selected]
    snapshot = CompletedImportCleanupSnapshot(
        len(grouped) + len(stale),
        len(ids),
        min(ids, default=None),
        max(ids, default=None),
        max(selected.values(), default=None),
        digest.hexdigest(),
    )
    return _DeferredScope(
        snapshot,
        dict(grouped.values()),
        len(unavailable),
        tuple(list(unavailable.values())[:_EXAMPLE_LIMIT]),
        selected,
    )


async def _load_snapshot(
    session: AsyncSession,
    job_id: int,
    action: CompletedImportCleanupAction,
) -> CompletedImportCleanupSnapshot:
    if action is CompletedImportCleanupAction.RECOVER_KNOWN_SERIES:
        plans = await load_known_series_recovery(session, job_id)
        digest = sha256()
        for plan in plans:
            digest.update(f"{plan.file_id}|{plan.cv_id}|{plan.evidence_digest}\n".encode())
        return CompletedImportCleanupSnapshot(
            len(plans),
            len(plans),
            plans[0].file_id if plans else None,
            plans[-1].file_id if plans else None,
            None,
            digest.hexdigest(),
        )
    if action is CompletedImportCleanupAction.RESOLVE_MIXED_FOLDER_FILES:
        resolutions = await _load_mixed_folder_resolutions(session, job_id)
        digest = sha256()
        for resolution in resolutions:
            digest.update(
                (
                    f"{resolution.file_id}|{resolution.target_series_id}|"
                    f"{resolution.target_issue_id}|{resolution.target_library_file_id or 0}|"
                    f"{resolution.source_library_file_id or 0}|"
                    f"{resolution.source_library_updated_at or ''}|"
                    f"{resolution.source_updated_at}\n"
                ).encode()
            )
        file_ids = [resolution.file_id for resolution in resolutions]
        return CompletedImportCleanupSnapshot(
            affected_count=len(resolutions),
            affected_file_count=len(resolutions),
            min_file_id=min(file_ids) if file_ids else None,
            max_file_id=max(file_ids) if file_ids else None,
            max_updated_at=max(
                (resolution.source_updated_at for resolution in resolutions),
                default=None,
            ),
            scope_digest=digest.hexdigest(),
        )
    filters = _file_filters(job_id, action)
    aggregate = (
        await session.execute(
            select(
                func.count(ImportedFile.id),
                func.min(ImportedFile.id),
                func.max(ImportedFile.id),
                func.max(ImportedFile.updated_at),
            ).where(*filters)
        )
    ).one()
    file_count = int(aggregate[0] or 0)
    if file_count == 0:
        return CompletedImportCleanupSnapshot(0, 0, None, None, None, sha256().hexdigest())

    digest = sha256()
    group_ids: set[int] = set()
    if file_count:
        result = await session.stream(
            select(
                ImportedFile.id,
                ImportedFile.conflict_group_id,
                ImportedFile.updated_at,
            )
            .where(*filters)
            .order_by(ImportedFile.id)
            .execution_options(yield_per=20_000)
        )
        try:
            async for rows in result.partitions(20_000):
                for file_id, conflict_group_id, updated_at in rows:
                    digest_line = (
                        f"file|{int(file_id)}|{int(conflict_group_id or 0)}|"
                        f"{updated_at.isoformat()}\n"
                    )
                    digest.update(digest_line.encode())
                    if conflict_group_id is not None:
                        group_ids.add(int(conflict_group_id))
        finally:
            await result.close()
    affected_count = (
        len(group_ids)
        if action is CompletedImportCleanupAction.ACCEPT_RECOMMENDED_CONFLICTS
        else file_count
    )
    updated_at_values: list[str] = []
    if aggregate[3] is not None:
        updated_at_values.append(aggregate[3].isoformat(timespec="microseconds"))
    return CompletedImportCleanupSnapshot(
        affected_count=affected_count,
        affected_file_count=file_count,
        min_file_id=int(aggregate[1]) if aggregate[1] is not None else None,
        max_file_id=int(aggregate[2]) if aggregate[2] is not None else None,
        max_updated_at=max(updated_at_values, default=None),
        scope_digest=digest.hexdigest(),
    )


async def count_completed_import_cleanup_scope(
    session: AsyncSession,
    job_id: int,
    action: CompletedImportCleanupAction,
) -> tuple[int, int]:
    """Return action and file counts without hashing the full preview scope."""
    if action is CompletedImportCleanupAction.RECOVER_KNOWN_SERIES:
        count = len(await load_known_series_recovery(session, job_id))
        return count, count
    if action is CompletedImportCleanupAction.RESOLVE_MIXED_FOLDER_FILES:
        count = len(await _load_mixed_folder_resolutions(session, job_id))
        return count, count
    if action is CompletedImportCleanupAction.RECHECK_DEFERRED_FILES:
        snapshot = (await _deferred_scope(session, job_id)).snapshot
        return snapshot.affected_count, snapshot.affected_file_count
    filters = _file_filters(job_id, action)
    file_count = int(
        (await session.scalar(select(func.count(ImportedFile.id)).where(*filters))) or 0
    )
    if action is not CompletedImportCleanupAction.ACCEPT_RECOMMENDED_CONFLICTS:
        return file_count, file_count
    group_count = int(
        (
            await session.scalar(
                select(func.count(func.distinct(ImportedFile.conflict_group_id))).where(*filters)
            )
        )
        or 0
    )
    return group_count, file_count


async def list_completed_import_cleanup_files(
    session: AsyncSession,
    job_id: int,
    action: CompletedImportCleanupAction,
    *,
    page: int = 1,
    page_size: int = 25,
) -> CompletedImportCleanupFilePage:
    """Return a bounded, deterministic page for user review."""
    await _load_completed_job(session, job_id)
    normalized_page = max(1, int(page))
    normalized_page_size = min(max(1, int(page_size)), 100)
    if action in {
        CompletedImportCleanupAction.RECHECK_DEFERRED_FILES,
        CompletedImportCleanupAction.RESOLVE_MIXED_FOLDER_FILES,
        CompletedImportCleanupAction.RECOVER_KNOWN_SERIES,
    }:
        eligible_file_ids = (
            list((await _deferred_scope(session, job_id)).representatives)
            if action is CompletedImportCleanupAction.RECHECK_DEFERRED_FILES
            else await _identity_recovery_file_ids(session, job_id, action)
        )
        total = len(eligible_file_ids)
        total_pages = max(1, (total + normalized_page_size - 1) // normalized_page_size)
        normalized_page = min(normalized_page, total_pages)
        page_file_ids = eligible_file_ids[
            (normalized_page - 1) * normalized_page_size : normalized_page * normalized_page_size
        ]
        items_by_id = {
            int(item.id): item
            for item in (
                await session.scalars(
                    select(ImportedFile).where(ImportedFile.id.in_(page_file_ids))
                )
            ).all()
        }
        items = tuple(items_by_id[file_id] for file_id in page_file_ids)
        return CompletedImportCleanupFilePage(
            items=items,
            total=total,
            page=normalized_page,
            page_size=normalized_page_size,
            total_pages=total_pages,
        )
    filters = _file_filters(job_id, action)
    total = int((await session.scalar(select(func.count(ImportedFile.id)).where(*filters))) or 0)
    total_pages = max(1, (total + normalized_page_size - 1) // normalized_page_size)
    normalized_page = min(normalized_page, total_pages)
    items = tuple(
        (
            await session.scalars(
                select(ImportedFile)
                .where(*filters)
                .order_by(ImportedFile.id)
                .offset((normalized_page - 1) * normalized_page_size)
                .limit(normalized_page_size)
            )
        ).all()
    )
    return CompletedImportCleanupFilePage(
        items=items,
        total=total,
        page=normalized_page,
        page_size=normalized_page_size,
        total_pages=total_pages,
    )


async def list_completed_import_cleanup_examples(
    session: AsyncSession,
    job_id: int,
    action: CompletedImportCleanupAction,
    *,
    limit: int = _EXAMPLE_LIMIT,
) -> tuple[str, ...]:
    """Return sanitized example filenames without hydrating the full scope."""
    if action in {
        CompletedImportCleanupAction.RESOLVE_MIXED_FOLDER_FILES,
        CompletedImportCleanupAction.RECOVER_KNOWN_SERIES,
    }:
        file_ids = (await _identity_recovery_file_ids(session, job_id, action))[:limit]
        names_by_id = {
            int(file_id): file_name
            for file_id, file_name in (
                await session.execute(
                    select(ImportedFile.id, ImportedFile.file_name).where(
                        ImportedFile.id.in_(file_ids)
                    )
                )
            ).all()
        }
        return tuple(_safe_example_name(names_by_id[file_id]) for file_id in file_ids)
    filters = _file_filters(job_id, action)
    if action is CompletedImportCleanupAction.RECHECK_DEFERRED_FILES:
        scope = await _deferred_scope(session, job_id)
        return tuple(list(scope.representatives.values())[: min(max(1, int(limit)), 10)])
    names = (
        await session.scalars(
            select(ImportedFile.file_name)
            .where(*filters)
            .order_by(ImportedFile.id)
            .limit(min(max(1, int(limit)), 10))
        )
    ).all()
    return tuple(_safe_example_name(name) for name in names)


async def summarize_completed_import_cleanup_scope(
    session: AsyncSession,
    job_id: int,
    action: CompletedImportCleanupAction,
    *,
    example_limit: int = _EXAMPLE_LIMIT,
) -> CompletedImportCleanupSummary:
    """Load a recovery-card summary without resolving mixed folders twice."""
    normalized_limit = min(max(1, int(example_limit)), 10)
    if action is CompletedImportCleanupAction.RECHECK_DEFERRED_FILES:
        scope = await _deferred_scope(session, job_id)
        return CompletedImportCleanupSummary(
            scope.snapshot.affected_count,
            scope.snapshot.affected_file_count,
            tuple(list(scope.representatives.values())[:normalized_limit]),
            scope.unavailable_count,
            scope.unavailable_examples,
        )
    if action not in {
        CompletedImportCleanupAction.RESOLVE_MIXED_FOLDER_FILES,
        CompletedImportCleanupAction.RECOVER_KNOWN_SERIES,
    }:
        affected_count, affected_file_count = await count_completed_import_cleanup_scope(
            session,
            job_id,
            action,
        )
        examples = (
            await list_completed_import_cleanup_examples(
                session,
                job_id,
                action,
                limit=normalized_limit,
            )
            if affected_count
            else ()
        )
        return CompletedImportCleanupSummary(
            affected_count=affected_count,
            affected_file_count=affected_file_count,
            examples=examples,
        )

    eligible_file_ids = await _identity_recovery_file_ids(session, job_id, action)
    file_ids = eligible_file_ids[:normalized_limit]
    names_by_id = {
        int(file_id): file_name
        for file_id, file_name in (
            await session.execute(
                select(ImportedFile.id, ImportedFile.file_name).where(ImportedFile.id.in_(file_ids))
            )
        ).all()
    }
    return CompletedImportCleanupSummary(
        affected_count=len(eligible_file_ids),
        affected_file_count=len(eligible_file_ids),
        examples=tuple(_safe_example_name(names_by_id[file_id]) for file_id in file_ids),
    )


async def _identity_recovery_file_ids(
    session: AsyncSession,
    job_id: int,
    action: CompletedImportCleanupAction,
) -> list[int]:
    if action is CompletedImportCleanupAction.RECOVER_KNOWN_SERIES:
        return [plan.file_id for plan in await load_known_series_recovery(session, job_id)]
    return [plan.file_id for plan in await _load_mixed_folder_resolutions(session, job_id)]


def _snapshot_payload(snapshot: CompletedImportCleanupSnapshot) -> dict[str, object]:
    return {
        "affected_count": snapshot.affected_count,
        "affected_file_count": snapshot.affected_file_count,
        "min_file_id": snapshot.min_file_id,
        "max_file_id": snapshot.max_file_id,
        "max_updated_at": snapshot.max_updated_at,
        "scope_digest": snapshot.scope_digest,
    }


def _load_token(token: str) -> Mapping[str, object]:
    try:
        payload = _serializer().loads(token, max_age=_PREVIEW_TOKEN_MAX_AGE_SECONDS)
    except SignatureExpired as exc:
        raise ValidationError("The cleanup preview expired. Preview the action again.") from exc
    except BadSignature as exc:
        raise ValidationError("The cleanup preview is invalid. Preview the action again.") from exc
    if not isinstance(payload, Mapping):
        raise ValidationError("The cleanup preview is invalid. Preview the action again.")
    return payload


def _snapshot_from_payload(payload: Mapping[str, object]) -> CompletedImportCleanupSnapshot:
    raw = payload.get("snapshot")
    if not isinstance(raw, Mapping):
        raise ValidationError("The cleanup preview is invalid. Preview the action again.")
    try:
        affected_count = int(raw["affected_count"])
        affected_file_count = int(raw["affected_file_count"])
        min_file_id = int(raw["min_file_id"]) if raw.get("min_file_id") is not None else None
        max_file_id = int(raw["max_file_id"]) if raw.get("max_file_id") is not None else None
    except (KeyError, TypeError, ValueError) as exc:
        raise ValidationError("The cleanup preview is invalid. Preview the action again.") from exc
    max_updated_at = raw.get("max_updated_at")
    scope_digest = raw.get("scope_digest")
    if not isinstance(max_updated_at, (str, type(None))) or not isinstance(scope_digest, str):
        raise ValidationError("The cleanup preview is invalid. Preview the action again.")
    return CompletedImportCleanupSnapshot(
        affected_count,
        affected_file_count,
        min_file_id,
        max_file_id,
        max_updated_at,
        scope_digest,
    )


async def preview_completed_import_cleanup(
    session: AsyncSession,
    job_id: int,
    action: CompletedImportCleanupAction,
    *,
    actor_id: int,
) -> CompletedImportCleanupPreview:
    """Return a bounded preview and actor-bound confirmation token."""
    job = await _load_completed_job(session, job_id)
    deferred = (
        await _deferred_scope(session, job_id)
        if action is CompletedImportCleanupAction.RECHECK_DEFERRED_FILES
        else None
    )
    snapshot = deferred.snapshot if deferred else await _load_snapshot(session, job_id, action)
    if snapshot.affected_count == 0:
        raise ValidationError("No files are eligible for this cleanup action.")
    examples = (
        tuple(list(deferred.representatives.values())[:_EXAMPLE_LIMIT])
        if deferred
        else await list_completed_import_cleanup_examples(
            session,
            job_id,
            action,
        )
    )
    token = str(
        _serializer().dumps(
            {
                "version": _PREVIEW_TOKEN_VERSION,
                "job_id": job.id,
                "action": action.value,
                "actor_id": actor_id,
                "snapshot": _snapshot_payload(snapshot),
            }
        )
    )
    return CompletedImportCleanupPreview(
        job_id=job.id,
        action=action,
        affected_count=snapshot.affected_count,
        affected_file_count=snapshot.affected_file_count,
        item_unit=(
            "group"
            if action is CompletedImportCleanupAction.ACCEPT_RECOMMENDED_CONFLICTS
            else "file"
        ),
        examples=examples,
        preview_token=token,
    )


def _validate_token(
    token: str,
    *,
    job_id: int,
    action: CompletedImportCleanupAction,
    actor_id: int,
) -> CompletedImportCleanupSnapshot:
    payload = _load_token(token)
    if (
        payload.get("version") != _PREVIEW_TOKEN_VERSION
        or payload.get("job_id") != job_id
        or payload.get("action") != action.value
        or payload.get("actor_id") != actor_id
    ):
        raise ValidationError("The cleanup preview does not match this job and action.")
    return _snapshot_from_payload(payload)


def _mark_skipped(file: ImportedFile, *, action: CompletedImportCleanupAction) -> None:
    diagnostics = dict(file.diagnostics or {})
    diagnostics["completed_import_cleanup"] = {
        "action": action.value,
        "resolved_at": datetime.now(UTC).isoformat(),
        "source_preserved": True,
    }
    file.status = ImportedFileStatus.SKIPPED
    file.include_in_import = False
    file.error_message = None
    file.match_method = "completed_import_cleanup"
    file.diagnostics = diagnostics


def _prepare_source_retry(file: ImportedFile) -> None:
    diagnostics = dict(file.diagnostics or {})
    raw_block = diagnostics.get("safety_block")
    raw_revalidation = diagnostics.get("source_revalidation")
    if isinstance(raw_block, Mapping):
        retry_evidence = dict(raw_block)
        diagnostics.pop("safety_block", None)
    elif isinstance(raw_revalidation, Mapping) and raw_revalidation.get("retryable") is True:
        retry_evidence = dict(raw_revalidation)
    else:
        raise ValidationError("A selected source failure no longer has safety evidence.")
    diagnostics["source_revalidation"] = {
        **retry_evidence,
        "kind": "source_revalidation",
        "retryable": True,
        "source": "completed_import_cleanup",
    }
    file.status = ImportedFileStatus.FAILED
    file.include_in_import = False
    file.diagnostics = diagnostics


async def _apply_file_action(
    session: AsyncSession,
    job: ImportJob,
    action: CompletedImportCleanupAction,
) -> tuple[set[int], tuple[int, ...], bool]:
    affected_series_ids: set[int] = set()
    affected_file_ids: list[int] = []
    requires_import_retry = False
    cursor = 0
    while True:
        files = list(
            (
                await session.scalars(
                    select(ImportedFile)
                    .where(*_file_filters(job.id, action), ImportedFile.id > cursor)
                    .order_by(ImportedFile.id)
                    .limit(_PAGE_SIZE)
                )
            ).all()
        )
        if not files:
            break
        cursor = int(files[-1].id)
        page_file_ids: list[int] = []
        for file in files:
            affected_series_ids.add(int(file.import_series_id))
            affected_file_ids.append(int(file.id))
            page_file_ids.append(int(file.id))
            if action in {
                CompletedImportCleanupAction.DISMISS_MISSING_REFERENCES,
                CompletedImportCleanupAction.SKIP_PROBABLE_COVERS,
                CompletedImportCleanupAction.SKIP_UNUSABLE_FILES,
            }:
                _mark_skipped(file, action=action)
            elif action is CompletedImportCleanupAction.ALLOW_OVERSIZED_FILES:
                apply_safety_allow_once_to_file(file, retry_import=True)
                requires_import_retry = True
            elif action is CompletedImportCleanupAction.RETRY_SOURCE_INSPECTION:
                _prepare_source_retry(file)
                requires_import_retry = True
            elif action is CompletedImportCleanupAction.NORMALIZE_ALREADY_OWNED:
                file.status = ImportedFileStatus.ALREADY_OWNED
                file.include_in_import = False
                file.error_message = None
            else:  # pragma: no cover - conflict groups use a separate path
                raise ValidationError("Unsupported file cleanup action.")
        await refresh_story_arc_entries_for_import_files(
            session,
            import_job_id=job.id,
            import_file_ids=page_file_ids,
        )
        await session.flush()
    return affected_series_ids, tuple(affected_file_ids), requires_import_retry


async def _apply_recommended_conflicts(
    session: AsyncSession,
    job: ImportJob,
) -> set[int]:
    eligible_group_ids = [
        int(group_id)
        for group_id in (
            await session.scalars(
                select(ImportedFile.conflict_group_id)
                .where(
                    ImportedFile.import_job_id == job.id,
                    ImportedFile.status == ImportedFileStatus.CONFLICT,
                    ImportedFile.conflict_group_id.in_(_eligible_conflict_groups(job.id)),
                )
                .distinct()
                .order_by(ImportedFile.conflict_group_id)
            )
        ).all()
        if group_id is not None
    ]
    if not eligible_group_ids:
        return set()
    affected_series_ids = set(
        await session.scalars(
            select(ImportedFile.import_series_id)
            .where(
                ImportedFile.import_job_id == job.id,
                ImportedFile.status == ImportedFileStatus.CONFLICT,
                ImportedFile.conflict_group_id.in_(eligible_group_ids),
            )
            .distinct()
        )
    )
    await session.execute(
        update(ImportedFile)
        .where(
            ImportedFile.import_job_id == job.id,
            ImportedFile.status == ImportedFileStatus.CONFLICT,
            ImportedFile.conflict_group_id.in_(eligible_group_ids),
            ImportedFile.is_preferred.is_(False),
        )
        .values(status=ImportedFileStatus.SKIPPED, include_in_import=False)
    )
    await session.execute(
        update(ImportedFile)
        .where(
            ImportedFile.import_job_id == job.id,
            ImportedFile.status == ImportedFileStatus.CONFLICT,
            ImportedFile.conflict_group_id.in_(eligible_group_ids),
            ImportedFile.is_preferred.is_(True),
            ImportedFile.match_confidence == "high",
        )
        .values(status=ImportedFileStatus.CONFIRMED, include_in_import=True)
    )
    await session.flush()
    return {int(series_id) for series_id in affected_series_ids}


async def _apply_mixed_folder_resolutions(
    session: AsyncSession,
    job: ImportJob,
    *,
    resolutions: tuple[_MixedFolderResolution, ...] | None = None,
    isolate_targets: bool = False,
) -> tuple[set[int], set[int]]:
    """Rebucket exact embedded identities while preserving every source artifact."""
    if resolutions is None:
        resolutions = await _load_mixed_folder_resolutions(session, int(job.id))
    if not resolutions:
        return set(), set()

    target_series_ids = {resolution.target_series_id for resolution in resolutions}
    target_series_by_id = {
        int(series.id): series
        for series in (
            await session.scalars(select(Series).where(Series.id.in_(target_series_ids)))
        ).all()
    }
    target_issue_by_id = {
        int(issue.id): issue
        for issue in (
            await session.scalars(
                select(Issue).where(
                    Issue.id.in_({resolution.target_issue_id for resolution in resolutions})
                )
            )
        ).all()
    }
    source_library_by_id = {
        int(library_file.id): library_file
        for library_file in (
            await session.scalars(
                select(LibraryFile).where(
                    LibraryFile.id.in_(
                        {
                            resolution.source_library_file_id
                            for resolution in resolutions
                            if resolution.source_library_file_id is not None
                        }
                    )
                )
            )
        ).all()
    }
    source_issue_by_id = {
        int(issue.id): issue
        for issue in (
            await session.scalars(
                select(Issue).where(
                    Issue.id.in_(
                        {
                            resolution.source_issue_id
                            for resolution in resolutions
                            if resolution.source_issue_id is not None
                        }
                    )
                )
            )
        ).all()
    }
    source_series_by_id = {
        int(series.id): series
        for series in (
            await session.scalars(
                select(Series).where(
                    Series.id.in_({issue.series_id for issue in source_issue_by_id.values()})
                )
            )
        ).all()
    }
    source_issue_owner_counts = {
        int(issue_id): int(owner_count)
        for issue_id, owner_count in (
            await session.execute(
                select(LibraryFile.issue_id, func.count(LibraryFile.id))
                .where(LibraryFile.issue_id.in_(set(source_issue_by_id)))
                .group_by(LibraryFile.issue_id)
            )
        ).all()
        if issue_id is not None
    }
    imported_target_by_series_id: dict[int, ImportedSeries] = {}
    existing_target_rows = list(
        (
            await session.scalars(
                select(ImportedSeries)
                .where(
                    ImportedSeries.import_job_id == job.id,
                    ImportedSeries.series_id.in_(target_series_ids),
                )
                .order_by(ImportedSeries.id)
            )
        ).all()
    )
    for imported_series in existing_target_rows:
        if imported_series.series_id is not None:
            imported_target_by_series_id.setdefault(int(imported_series.series_id), imported_series)

    affected_series_ids: set[int] = set()
    retry_series_ids: set[int] = set()
    affected_file_ids: list[int] = []
    isolated_targets: dict[int, ImportedSeries] = {}
    files_by_id = {
        file.id: file
        for ids in batched([row.file_id for row in resolutions], 400)
        for file in await session.scalars(select(ImportedFile).where(ImportedFile.id.in_(ids)))
    }
    for resolution in resolutions:
        target_map = (
            isolated_targets
            if isolate_targets
            and resolution.source_library_file_id is None
            and resolution.target_library_file_id is None
            else imported_target_by_series_id
        )
        target_import_series = target_map.get(resolution.target_series_id)
        if target_import_series is None:
            target_series = target_series_by_id[resolution.target_series_id]
            target_import_series = ImportedSeries(
                import_job_id=job.id,
                raw_series_name=target_series.title,
                raw_year=target_series.year_start,
                file_count=0,
                sample_paths=[],
                has_files=True,
                cv_id=target_series.comicvine_id,
                cv_title=target_series.title,
                cv_year=target_series.year_start,
                cv_match_score=1.0,
                cv_match_method="completed_import_mixed_folder_recovery",
                status=ImportSeriesStatus.DUPLICATE,
                selected_for_import=False,
                series_id=target_series.id,
                diagnostics={
                    "kind": "completed_import_mixed_folder_recovery",
                    "existing_series_id": target_series.id,
                    "source_preserved": True,
                },
            )
            session.add(target_import_series)
            await session.flush()
            target_map[resolution.target_series_id] = target_import_series

        imported_file = files_by_id.get(resolution.file_id)
        if imported_file is None:  # pragma: no cover - signed snapshot guards deletion
            raise ValidationError("A mixed-folder file disappeared. Preview the action again.")
        affected_file_ids.append(int(imported_file.id))
        diagnostics = dict(imported_file.diagnostics or {})
        diagnostics["completed_import_cleanup"] = {
            "action": CompletedImportCleanupAction.RESOLVE_MIXED_FOLDER_FILES.value,
            "resolved_at": datetime.now(UTC).isoformat(),
            "source_preserved": True,
            "evidence_source": resolution.evidence_source,
            "source_import_series_id": resolution.source_import_series_id,
            "source_import_series_name": resolution.source_import_series_name,
            "source_issue_id": resolution.source_issue_id,
            "source_library_file_id": resolution.source_library_file_id,
            "source_series_name": resolution.source_series_name,
            "target_import_series_id": target_import_series.id,
            "target_series_id": resolution.target_series_id,
            "target_series_title": resolution.target_series_title,
            "target_issue_id": resolution.target_issue_id,
            "target_issue_number": resolution.target_issue_number_text,
        }
        imported_file.import_series_id = int(target_import_series.id)
        imported_file.parsed_series = resolution.target_series_title
        imported_file.parsed_issue_number = resolution.target_issue_number
        imported_file.issue_number_raw = resolution.target_issue_number_text
        imported_file.matched_issue_id = resolution.target_issue_id
        imported_file.matched_issue_cv_id = resolution.target_issue_cv_id
        imported_file.match_confidence = "high"
        imported_file.match_method = "completed_import_metadata_reassignment"
        imported_file.conflict_group_id = None
        imported_file.duplicate_group_id = None
        imported_file.duplicate_of_file_id = None
        imported_file.is_preferred = False
        imported_file.error_message = None
        imported_file.diagnostics = diagnostics
        source_library_file = (
            source_library_by_id.get(resolution.source_library_file_id)
            if resolution.source_library_file_id is not None
            else None
        )
        target_issue = target_issue_by_id[resolution.target_issue_id]
        if source_library_file is not None:
            source_issue_id_before = source_library_file.issue_id
            previous_issue = (
                source_issue_by_id.get(resolution.source_issue_id)
                if resolution.source_issue_id is not None
                else None
            )
            if source_library_file.issue_id == resolution.target_issue_id:
                imported_file.status = ImportedFileStatus.IMPORTED
                imported_file.include_in_import = False
                imported_file.library_file_id = source_library_file.id
                target_issue.status = IssueStatus.OWNED
            elif (
                resolution.target_library_file_id is not None
                and resolution.target_library_file_id != source_library_file.id
            ):
                imported_file.status = ImportedFileStatus.ALREADY_OWNED
                imported_file.include_in_import = False
                imported_file.library_file_id = resolution.target_library_file_id
                await session.delete(source_library_file)
                target_issue.status = IssueStatus.OWNED
            else:
                source_library_file.issue_id = resolution.target_issue_id
                imported_file.status = ImportedFileStatus.IMPORTED
                imported_file.include_in_import = False
                imported_file.library_file_id = source_library_file.id
                target_issue.status = IssueStatus.OWNED
            if previous_issue is not None and previous_issue.id != resolution.target_issue_id:
                previous_series = source_series_by_id.get(int(previous_issue.series_id))
                remaining_owners = source_issue_owner_counts.get(int(previous_issue.id), 0)
                if source_issue_id_before == previous_issue.id:
                    remaining_owners = max(0, remaining_owners - 1)
                    source_issue_owner_counts[int(previous_issue.id)] = remaining_owners
                if remaining_owners:
                    previous_issue.status = IssueStatus.OWNED
                else:
                    previous_issue.status = (
                        IssueStatus.WANTED
                        if previous_series is not None and previous_series.monitored
                        else IssueStatus.SKIPPED
                    )
        elif resolution.target_library_file_id is not None:
            imported_file.status = ImportedFileStatus.ALREADY_OWNED
            imported_file.include_in_import = False
            imported_file.library_file_id = resolution.target_library_file_id
            target_issue.status = IssueStatus.OWNED
        else:
            imported_file.status = ImportedFileStatus.CONFIRMED
            imported_file.include_in_import = True
            retry_series_ids.add(int(target_import_series.id))
            target_import_series.status = ImportSeriesStatus.DUPLICATE
            target_import_series.selected_for_import = True
            target_import_series.error_message = None

        affected_series_ids.update(
            {resolution.source_import_series_id, int(target_import_series.id)}
        )
    await refresh_story_arc_entries_for_import_files(
        session,
        import_job_id=job.id,
        import_file_ids=affected_file_ids,
    )
    await session.flush()
    return affected_series_ids, retry_series_ids


async def _prepare_series_for_retry(
    session: AsyncSession,
    job: ImportJob,
    series_ids: set[int],
) -> bool:
    if not series_ids:
        return False
    remaining_conflicts = set(
        await session.scalars(
            select(ImportedFile.import_series_id)
            .where(
                ImportedFile.import_series_id.in_(series_ids),
                ImportedFile.status == ImportedFileStatus.CONFLICT,
            )
            .distinct()
        )
    )
    retry_series_ids = sorted(series_ids - {int(value) for value in remaining_conflicts})
    if not retry_series_ids:
        return False
    await session.execute(
        update(ImportedSeries)
        .where(ImportedSeries.id.in_(retry_series_ids))
        .values(
            status=ImportSeriesStatus.CONFIRMED,
            selected_for_import=True,
            error_message=None,
        )
    )
    job.status = ImportJobStatus.IMPORTING
    job.error_message = None
    return True


async def _apply_known_series_recovery(session: AsyncSession, job: ImportJob) -> set[int]:
    plans = await load_known_series_recovery(session, job.id)
    sources: set[int] = set()
    targets: dict[int, ImportedSeries] = {}
    for batch in batched(plans, 400):
        items = {
            item.id: item
            for item in (
                await session.scalars(
                    select(ImportedSeries).where(
                        ImportedSeries.id.in_({plan.series_id for plan in batch})
                    )
                )
            ).all()
        }
        files = {
            file.id: file
            for file in (
                await session.scalars(
                    select(ImportedFile).where(
                        ImportedFile.id.in_([plan.file_id for plan in batch])
                    )
                )
            ).all()
        }
        for plan in batch:
            item = items.get(plan.series_id)
            file = files.get(plan.file_id)
            if item is None or file is None:
                raise ValidationError("Recovery evidence disappeared. Preview the action again.")
            sources.add(item.id)
            target = targets.get(item.id)
            if target is None:
                candidate = dict(item.diagnostics or {}).get("selected_candidate")
                candidate = candidate if isinstance(candidate, dict) else {}
                target = ImportedSeries(
                    import_job_id=job.id,
                    raw_series_name=item.raw_series_name,
                    raw_year=item.raw_year,
                    raw_publisher=item.raw_publisher,
                    source_folder=item.source_folder,
                    cv_id=plan.cv_id,
                    cv_title=item.raw_series_name,
                    cv_year=item.raw_year,
                    cv_issue_count=candidate.get("issue_count"),
                    cv_match_method=plan.match_method,
                    cv_match_score=1.0,
                    status=ImportSeriesStatus.CONFIRMED,
                    selected_for_import=True,
                    has_files=True,
                    diagnostics={
                        "kind": "known_series_recovery",
                        "source_import_series_id": item.id,
                        "source_preserved": True,
                        "file_identity_review_required": True,
                    },
                )
                session.add(target)
                await session.flush()
                targets[item.id] = target
            file.import_series_id = target.id
            _apply_known_series_file(file, plan)
        await refresh_story_arc_entries_for_import_files(
            session,
            import_job_id=job.id,
            import_file_ids=list(files),
        )
        await session.flush()
    target_ids = {item.id for item in targets.values()}
    await refresh_recovered_groups(session, job, sources | target_ids)
    return target_ids


def _apply_known_series_file(
    file: ImportedFile,
    plan: KnownSeriesRecovery,
) -> None:
    file.status = ImportedFileStatus.CONFIRMED
    file.include_in_import = True
    file.matched_issue_cv_id = int(plan.summary["provider_id"])
    file.match_confidence = "high"
    file.match_method = "comicvine_id"
    file.error_message = None
    file.diagnostics = {
        **dict(file.diagnostics or {}),
        "target_issue_summary": plan.summary,
        "completed_import_cleanup": {
            "action": CompletedImportCleanupAction.RECOVER_KNOWN_SERIES.value,
            "source_import_series_id": plan.series_id,
            "evidence_digest": plan.evidence_digest,
            "source_preserved": True,
            "resolved_at": datetime.now(UTC).isoformat(),
        },
    }


async def apply_completed_import_cleanup(
    session: AsyncSession,
    job_id: int,
    action: CompletedImportCleanupAction,
    *,
    actor_id: int,
    preview_token: str,
    actor_username: str | None = None,
    source_ip: str | None = None,
    background: bool = False,
) -> CompletedImportCleanupResult:
    """Apply exactly the previewed cleanup scope without touching source files."""
    job = await _load_completed_job(session, job_id)
    preview_snapshot = _validate_token(
        preview_token,
        job_id=job_id,
        action=action,
        actor_id=actor_id,
    )
    deferred = (
        await _deferred_scope(session, job_id)
        if action is CompletedImportCleanupAction.RECHECK_DEFERRED_FILES
        else None
    )
    current_snapshot = (
        deferred.snapshot if deferred else await _load_snapshot(session, job_id, action)
    )
    if current_snapshot != preview_snapshot:
        raise ValidationError("The cleanup scope changed. Preview the action again.")

    if action is CompletedImportCleanupAction.RECHECK_DEFERRED_FILES:
        from pullbox.services.import_pending_recovery import pending_scope
        from pullbox.services.import_reference_recovery import reference_candidates
        from pullbox.services.import_retry_helpers import require_retained_import_destination

        require_retained_import_destination(job)
        assert deferred is not None
        stale_series_ids = [int(item.id) for item in await load_empty_stale_series(session, job_id)]
        job.progress_snapshot = {
            **dict(job.progress_snapshot or {}),
            "deferred_recovery": {
                "state": "queued",
                "run_id": uuid4().hex,
                "series_ids": [],
                "stale_series_ids": stale_series_ids,
                "selected_sources": deferred.selected,
                "reference_candidates": {
                    k: v
                    for k, v in (await reference_candidates(session, job_id)).items()
                    if str(k) in deferred.selected
                },
                "pending_files": {
                    k: v
                    for k, v in (await pending_scope(session, job_id)).items()
                    if str(k) in deferred.selected
                },
                "actor_id": actor_id,
            },
            "mode": "import",
            "phase": "deferred_recovery",
            "progress": 0,
            "message": "Queued deferred file recovery...",
        }
        job.status = ImportJobStatus.IMPORTING
        job.error_message = None
        affected_series_ids = set()
        affected_file_ids: tuple[int, ...] = ()
        requires_import_retry = True
    elif action is CompletedImportCleanupAction.RECOVER_KNOWN_SERIES:
        from pullbox.services.import_retry_helpers import require_retained_import_destination

        require_retained_import_destination(job)
        affected_series_ids = await _apply_known_series_recovery(session, job)
        affected_file_ids = ()
        requires_import_retry = await _prepare_series_for_retry(session, job, affected_series_ids)
        job.progress_snapshot = {
            **dict(job.progress_snapshot or {}),
            "deferred_recovery": {
                "state": "prepared",
                "run_id": uuid4().hex,
                "series_ids": sorted(affected_series_ids),
                "actor_id": actor_id,
                "action": action.value,
            },
            "mode": "import",
            "phase": "deferred_recovery",
            "progress": 0,
            "message": "Queued recovery of verified files...",
        }
    elif action is CompletedImportCleanupAction.ACCEPT_RECOMMENDED_CONFLICTS:
        affected_series_ids = await _apply_recommended_conflicts(session, job)
        affected_file_ids = ()
        requires_import_retry = await _prepare_series_for_retry(session, job, affected_series_ids)
    elif action is CompletedImportCleanupAction.RESOLVE_MIXED_FOLDER_FILES:
        affected_file_ids = ()
        if background:
            from pullbox.services.import_retry_helpers import require_retained_import_destination

            require_retained_import_destination(job)
            resolutions = await _load_mixed_folder_resolutions(session, job.id)
            job.progress_snapshot = {
                **dict(job.progress_snapshot or {}),
                "deferred_recovery": {
                    "state": "mixed_folder",
                    "action": action.value,
                    "run_id": uuid4().hex,
                    "series_ids": [],
                    "actor_id": actor_id,
                    "mixed_resolutions": [asdict(row) for row in resolutions],
                    "mixed_cursor": 0,
                },
                "mode": "import",
                "phase": "deferred_recovery",
                "progress": 0,
                "message": "Queued mixed-folder recovery...",
            }
            job.status = ImportJobStatus.IMPORTING
            job.error_message = None
            affected_series_ids = set()
            requires_import_retry = True
        else:
            affected_series_ids, retry_series_ids = await _apply_mixed_folder_resolutions(
                session, job
            )
            requires_import_retry = await _prepare_series_for_retry(session, job, retry_series_ids)
    else:
        affected_series_ids, affected_file_ids, requires_import_retry = await _apply_file_action(
            session, job, action
        )
        if action is CompletedImportCleanupAction.ALLOW_OVERSIZED_FILES:
            requires_import_retry = await _prepare_series_for_retry(
                session, job, affected_series_ids
            )

    if action is not CompletedImportCleanupAction.RECHECK_DEFERRED_FILES and not (
        background and action is CompletedImportCleanupAction.RESOLVE_MIXED_FOLDER_FILES
    ):
        await recompute_file_counters(session, job, series_ids=sorted(affected_series_ids))
        await recompute_series_counters(session, job)
    result = CompletedImportCleanupResult(
        job_id=job.id,
        action=action,
        affected_count=preview_snapshot.affected_count,
        affected_file_count=preview_snapshot.affected_file_count,
        requires_import_retry=requires_import_retry,
        retry_file_ids=(
            affected_file_ids
            if action is CompletedImportCleanupAction.RETRY_SOURCE_INSPECTION
            else ()
        ),
    )
    item_unit = (
        "group"
        if action is CompletedImportCleanupAction.ACCEPT_RECOMMENDED_CONFLICTS
        else "follow-up item"
        if action is CompletedImportCleanupAction.RECHECK_DEFERRED_FILES
        else "file"
    )
    session.add(
        ImportJobLog(
            import_job_id=job.id,
            level="INFO",
            event="import_completed_cleanup_applied",
            message=(
                f"Applied {action.value} to {result.affected_count} "
                f"{item_unit}"
                f"{'s' if result.affected_count != 1 else ''}."
            ),
            data={
                "action": action.value,
                "affected_count": result.affected_count,
                "affected_file_count": result.affected_file_count,
                "requires_import_retry": result.requires_import_retry,
                "source_preserved": True,
            },
        )
    )
    await AuditService.log_event(
        session,
        AuditEventType.IMPORT_RECOVERY_BULK_ACTION,
        source_ip=source_ip,
        user_id=actor_id,
        username=actor_username,
        detail="Completed import recovery action applied.",
        metadata={
            "job_id": job.id,
            "action": action.value,
            "affected_count": result.affected_count,
            "affected_file_count": result.affected_file_count,
            "source_preserved": True,
        },
    )
    await session.flush()
    return result
