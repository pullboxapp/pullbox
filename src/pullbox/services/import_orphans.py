"""Post-import orphaned-series and failed-series recovery helpers."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

from sqlalchemy import and_, or_, update
from sqlalchemy import func as sa_func
from sqlalchemy import select as sa_select

from pullbox.core.exceptions import NotFoundError, ValidationError
from pullbox.core.release_parser import parse_release_title
from pullbox.models.import_job import (
    ImportControlRequest,
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportJob,
    ImportJobStatus,
    ImportSeriesStatus,
    ImportSourceType,
)
from pullbox.models.issue import Issue, IssueType
from pullbox.models.series import Series
from pullbox.services.import_counters import recompute_file_counters, recompute_series_counters
from pullbox.services.import_file_issue_signals import (
    candidate_issue_number,
    candidate_issue_number_text,
    comicinfo_issue_number,
    filename_issue_number,
    recovery_issue_number_text,
    volume_issue_number,
)
from pullbox.services.import_file_resolution import load_issue_lookup_for_series
from pullbox.services.import_file_selection import set_review_file_selection
from pullbox.services.import_history_scope import pending_issue_choice
from pullbox.services.import_job_actions import build_series_created_action_payload
from pullbox.services.import_job_execution_items import ensure_target_issue_summary_for_import_file
from pullbox.services.import_mylar_followup import (
    conflict_file,
    needs_mylar_conflict_review,
    recorded_mylar_series,
    registered_mylar_series,
    skip_conflicts,
)
from pullbox.services.import_recovery_identity import conflicts_with_review_series
from pullbox.services.import_retry_helpers import require_retained_import_destination
from pullbox.services.import_review_recheck import prepare_retryable_failed_sources_for_retry
from pullbox.services.import_terminal_recovery import allows_terminal_import_recovery

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql import Select
    from sqlalchemy.sql.elements import ColumnElement

    from pullbox.providers.base import SeriesMetadata
    from pullbox.schemas.import_job import OrphanRecoveryDecision, RecoverOrphanRequest

    ProgressCallback = Callable[..., Awaitable[None] | None]
    ProcessSeriesFilesFunc = Callable[..., Awaitable[tuple[int, int]]]
    RecordActionFunc = Callable[..., Awaitable[Any]]
    RecomputeFileCountersFunc = Callable[..., Awaitable[None]]
    RecomputeSeriesCountersFunc = Callable[..., Awaitable[None]]


class ImportEventLogger(Protocol):
    """Callable contract for writing structured import-job events."""

    def __call__(
        self,
        session: AsyncSession,
        job_id: int,
        level: str,
        event: str,
        message: str | None = None,
        **kwargs: Any,
    ) -> Awaitable[None]: ...


class MetadataServiceLike(Protocol):
    """Subset of MetadataService used by delayed orphan assignment."""

    async def get_series_metadata(
        self,
        comicvine_id: int,
    ) -> SeriesMetadata: ...


class RecoverySeriesServiceLike(Protocol):
    """Subset of SeriesService needed to create the target library series."""

    async def add_from_comicvine(
        self,
        session: AsyncSession,
        comicvine_id: int,
        library_root_id: int | None = None,
        *,
        search_on_add: bool = False,
    ) -> Series: ...


_ACTIVE_ORPHAN_STATUSES = (
    ImportSeriesStatus.NO_MATCH,
    ImportSeriesStatus.RECOVERY_PENDING,
)
_UNRESOLVED_TARGET_ERROR = "Could not resolve to a library issue"


ORPHAN_DECISION_STATUSES = (
    ImportedFileStatus.PENDING,
    ImportedFileStatus.MATCHED,
    ImportedFileStatus.CONFIRMED,
    ImportedFileStatus.CONFLICT,
    ImportedFileStatus.NO_MATCH,
)


def requires_orphan_issue_decision(file: ImportedFile) -> bool:
    """Return whether Follow-up should ask for an issue assignment or skip."""
    if file.status is ImportedFileStatus.FAILED:
        block = dict(file.diagnostics or {}).get("source_revalidation")
        return isinstance(block, dict) and block.get("code") == "source_identity_changed"
    return file.status in ORPHAN_DECISION_STATUSES


def _saved_target_provider_ids(file: ImportedFile) -> set[int]:
    diagnostics = dict(file.diagnostics or {})
    raw_summary = diagnostics.get("target_issue_summary")
    summary = raw_summary if isinstance(raw_summary, dict) else {}
    raw_values: tuple[object, ...] = (
        file.matched_issue_cv_id,
        file.comicvine_issue_id,
        summary.get("provider_id"),
    )
    provider_ids: set[int] = set()
    for raw_value in raw_values:
        if raw_value is None:
            continue
        try:
            provider_ids.add(int(str(raw_value)))
        except ValueError:
            provider_ids.add(-1)
    return provider_ids


def _source_issue_type_matches(file: ImportedFile, issue: Issue) -> bool:
    diagnostics = dict(file.diagnostics or {})
    source_metadata = diagnostics.get("source_metadata")
    filename_parse = (
        source_metadata.get("filename_parse") if isinstance(source_metadata, dict) else None
    )
    raw_issue_type = diagnostics.get("source_issue_type") or (
        filename_parse.get("issue_type") if isinstance(filename_parse, dict) else None
    )
    if raw_issue_type:
        try:
            return IssueType(str(raw_issue_type)) is issue.issue_type
        except ValueError:
            return False
    parsed = parse_release_title(file.file_name or "")
    return parsed is None or parsed.issue_type is issue.issue_type


def _failed_target_issue_number(file: ImportedFile) -> float | None:
    """Return affirmative issue-number evidence without treating volume as issue."""
    exact_number = candidate_issue_number_text(file)
    if exact_number is not None:
        return candidate_issue_number(file)
    filename_number = filename_issue_number(file)
    if filename_number is not None:
        return filename_number
    if file.parsed_issue_number is not None and volume_issue_number(file) is None:
        return file.parsed_issue_number
    return comicinfo_issue_number(file)


async def _resolve_proven_failed_target(
    session: AsyncSession,
    item: ImportedSeries,
    file: ImportedFile,
    *,
    cv_id_to_issue: dict[int, Issue],
    exact_number_to_issue: dict[str, Issue],
    number_to_issue: dict[float, Issue],
) -> Issue | None:
    """Resolve only an exact target inside the already identified local series."""
    if item.series_id is None:
        return None
    if file.matched_issue_id is not None:
        saved_issue = await session.get(Issue, file.matched_issue_id)
        if saved_issue is not None and saved_issue.series_id == item.series_id:
            return saved_issue
        return None

    provider_ids = _saved_target_provider_ids(file)
    if provider_ids:
        if len(provider_ids) != 1:
            return None
        return cv_id_to_issue.get(next(iter(provider_ids)))

    exact_number = candidate_issue_number_text(file)
    if exact_number is not None:
        issue = exact_number_to_issue.get(exact_number)
    else:
        issue_number = _failed_target_issue_number(file)
        issue = number_to_issue.get(issue_number) if issue_number is not None else None
    if (
        issue is None
        or recovery_issue_number_text(file, issue.issue_number) != issue.effective_issue_number_text
        or conflicts_with_review_series(file, issue.series.title)
    ):
        return None
    return issue if _source_issue_type_matches(file, issue) else None


def _prepare_exact_target_retry(file: ImportedFile, issue: Issue) -> None:
    diagnostics = dict(file.diagnostics or {})
    diagnostics["previous_import_error"] = file.error_message
    diagnostics["completed_import_follow_up"] = {
        "resolution": "exact_issue_target",
        "resolved_at": datetime.now(UTC).isoformat(),
        "source_preserved": True,
    }
    file.status = ImportedFileStatus.CONFIRMED
    file.include_in_import = True
    file.matched_issue_id = issue.id
    file.matched_issue_cv_id = issue.comicvine_id
    file.match_confidence = "high"
    file.match_method = "completed_import_exact_target"
    file.error_message = None
    file.diagnostics = diagnostics


def _defer_target_to_follow_up(file: ImportedFile) -> None:
    diagnostics = dict(file.diagnostics or {})
    diagnostics["previous_import_error"] = file.error_message
    diagnostics["completed_import_follow_up"] = {
        "resolution": "issue_decision_required",
        "resolved_at": datetime.now(UTC).isoformat(),
        "source_preserved": True,
    }
    file.status = ImportedFileStatus.NO_MATCH
    file.include_in_import = False
    file.matched_issue_id = None
    file.error_message = "Choose the correct issue in Follow-up."
    file.diagnostics = diagnostics


async def _prepare_terminal_follow_up(
    session: AsyncSession,
    job: ImportJob,
) -> tuple[set[int], set[int], int]:
    """Repair legacy terminal outcomes before retrying only proven work."""
    affected_series_ids: set[int] = set()
    retry_series_ids: set[int] = set()
    target_rows = list(
        (
            await session.execute(
                sa_select(ImportedSeries, ImportedFile)
                .join(ImportedFile, ImportedFile.import_series_id == ImportedSeries.id)
                .where(
                    ImportedSeries.import_job_id == job.id,
                    ImportedFile.status == ImportedFileStatus.FAILED,
                    ImportedFile.error_message == _UNRESOLVED_TARGET_ERROR,
                )
                .order_by(ImportedFile.id)
            )
        ).all()
    )
    issue_lookups: dict[int, tuple[dict[int, Issue], dict[str, Issue], dict[float, Issue]]] = {}
    for item, file in target_rows:
        if item.series_id is not None and item.series_id not in issue_lookups:
            issue_lookups[item.series_id] = await load_issue_lookup_for_series(
                session,
                item.series_id,
            )
        lookup = issue_lookups.get(item.series_id or -1, ({}, {}, {}))
        issue = await _resolve_proven_failed_target(
            session,
            item,
            file,
            cv_id_to_issue=lookup[0],
            exact_number_to_issue=lookup[1],
            number_to_issue=lookup[2],
        )
        if issue is None:
            _defer_target_to_follow_up(file)
        else:
            _prepare_exact_target_retry(file, issue)
            retry_series_ids.add(item.id)
        affected_series_ids.add(item.id)

    imported_series_ids = set(
        await session.scalars(
            sa_select(ImportedFile.import_series_id)
            .where(
                ImportedFile.import_job_id == job.id,
                ImportedFile.status == ImportedFileStatus.IMPORTED,
            )
            .distinct()
        )
    )
    failed_series = list(
        await session.scalars(
            sa_select(ImportedSeries).where(
                ImportedSeries.import_job_id == job.id,
                ImportedSeries.status == ImportSeriesStatus.FAILED,
            )
        )
    )
    normalized_series_count = 0
    for item in failed_series:
        previous_error = item.error_message
        if item.id in imported_series_ids:
            item.status = ImportSeriesStatus.IMPORTED
        elif item.error_message == "No ComicVine ID available":
            item.status = ImportSeriesStatus.NO_MATCH
            item.selected_for_import = False
        elif item.error_message == "No eligible files available for import" or (
            item.id in affected_series_ids
        ):
            item.status = ImportSeriesStatus.RECOVERY_PENDING
            item.selected_for_import = False
        else:
            continue
        item.error_message = None
        item.diagnostics = {
            **dict(item.diagnostics or {}),
            "previous_series_error": previous_error,
            "completed_import_follow_up": {
                "resolution": "series_status_repaired",
                "resolved_at": datetime.now(UTC).isoformat(),
                "source_preserved": True,
            },
        }
        normalized_series_count += 1
        affected_series_ids.add(item.id)

    if affected_series_ids:
        await recompute_file_counters(session, job, series_ids=sorted(affected_series_ids))
        await recompute_series_counters(session, job)
    return affected_series_ids, retry_series_ids, normalized_series_count


def _active_issue_recovery_clause() -> ColumnElement[bool]:
    """Return the query clause for issue-only follow-up under imported series."""
    return or_(
        and_(
            or_(
                ImportedSeries.status == ImportSeriesStatus.IMPORTED,
                and_(
                    ImportedSeries.status == ImportSeriesStatus.DUPLICATE,
                    ImportedSeries.cv_match_method.in_(["metron_id", "gcd_id", "library_review"]),
                ),
            ),
            sa_select(ImportedFile.id)
            .where(
                ImportedFile.import_series_id == ImportedSeries.id,
                or_(ImportedFile.status == ImportedFileStatus.NO_MATCH, pending_issue_choice()),
            )
            .exists(),
        ),
        and_(
            ImportJob.source_type == ImportSourceType.MYLAR3,
            ImportedSeries.status == ImportSeriesStatus.DUPLICATE,
            ImportedSeries.cv_match_method == "mylar3_cv_id",
            ImportedSeries.series_id.is_not(None),
            sa_select(ImportedFile.id)
            .where(ImportedFile.import_series_id == ImportedSeries.id, conflict_file())
            .exists(),
        ),
    )


def active_orphan_clause() -> ColumnElement[bool]:
    """Return the combined query clause for all active unmatched follow-up rows."""
    return or_(
        ImportedSeries.status.in_(_ACTIVE_ORPHAN_STATUSES),
        _active_issue_recovery_clause(),
    )


def is_active_orphan_row(item: ImportedSeries | None) -> bool:
    """Return True when a row should appear in active import Follow-up."""
    return bool(
        item is not None
        and (
            item.status in _ACTIVE_ORPHAN_STATUSES
            or (item.status == ImportSeriesStatus.IMPORTED and int(item.files_no_match or 0) > 0)
        )
    )


def apply_orphan_recovery_decisions(
    *,
    item: ImportedSeries,
    files: list[ImportedFile],
    decisions: list[OrphanRecoveryDecision],
    cv_id_to_issue: dict[int, Issue],
) -> None:
    """Apply delayed unmatched-recovery file decisions to import file rows."""
    files_by_id = {imp_file.id: imp_file for imp_file in files}
    for decision in decisions:
        imp_file = files_by_id.get(decision.imported_file_id)
        if imp_file is None or imp_file.import_series_id != item.id:
            raise NotFoundError("ImportedFile", decision.imported_file_id)

        if decision.action == "skip":
            imp_file.status = ImportedFileStatus.SKIPPED
            imp_file.matched_issue_id = None
            imp_file.matched_issue_cv_id = None
            imp_file.match_confidence = None
            imp_file.match_method = "orphan_recovery_skip"
            imp_file.error_message = None
            imp_file.diagnostics = {
                **dict(imp_file.diagnostics or {}),
                "kind": "orphan_recovery",
                "resolution": "skipped",
            }
            continue

        if decision.issue_cv_id is None:
            raise ValidationError("Assigned recovery decisions require a ComicVine issue.")
        issue = cv_id_to_issue.get(decision.issue_cv_id)
        if issue is None:
            raise ValidationError(
                f"ComicVine issue {decision.issue_cv_id} is not available for this series."
            )

        imp_file.status = ImportedFileStatus.MATCHED
        imp_file.matched_issue_id = issue.id
        imp_file.matched_issue_cv_id = issue.comicvine_id
        imp_file.match_confidence = "manual"
        imp_file.match_method = "orphan_recovery"
        imp_file.error_message = None
        imp_file.diagnostics = {
            **dict(imp_file.diagnostics or {}),
            "kind": "orphan_recovery",
            "resolution": "assigned",
        }
        set_review_file_selection(imp_file, True)


def summarize_orphan_recovery_result(
    *,
    item: ImportedSeries,
    files: list[ImportedFile],
) -> dict[str, Any]:
    """Summarize delayed orphan recovery after file processing finishes."""
    imported_count = sum(1 for imp_file in files if imp_file.status == ImportedFileStatus.IMPORTED)
    skipped_count = sum(1 for imp_file in files if imp_file.status == ImportedFileStatus.SKIPPED)
    failed_count = sum(1 for imp_file in files if imp_file.status == ImportedFileStatus.FAILED)
    files_remaining = sum(
        1
        for imp_file in files
        if imp_file.status not in {ImportedFileStatus.IMPORTED, ImportedFileStatus.SKIPPED}
    )

    item.status = (
        ImportSeriesStatus.IMPORTED
        if imported_count > 0 and files_remaining == 0
        else ImportSeriesStatus.RECOVERY_PENDING
    )
    return {
        "imported_series_id": item.id,
        "status": item.status,
        "series_id": item.series_id,
        "imported_count": imported_count,
        "skipped_count": skipped_count,
        "failed_count": failed_count,
        "files_remaining": files_remaining,
    }


async def recover_orphan(
    session: AsyncSession,
    job: ImportJob,
    item: ImportedSeries,
    request: RecoverOrphanRequest,
    *,
    series_service: RecoverySeriesServiceLike,
    process_series_files: ProcessSeriesFilesFunc,
    record_action: RecordActionFunc,
    recompute_file_counters: RecomputeFileCountersFunc,
    recompute_series_counters: RecomputeSeriesCountersFunc,
    log_event: ImportEventLogger,
    progress_callback: ProgressCallback | None = None,
    actor_id: int | None = None,
) -> dict[str, Any]:
    """Create/reuse the local series and import selected files for delayed recovery."""
    if await needs_mylar_conflict_review(session, job, item):
        skipped = await skip_conflicts(session, job, item, request)
        await recompute_file_counters(session, job, series_ids=[item.id])
        await log_event(
            session,
            job.id,
            "INFO",
            "mylar_conflicting_files_skipped",
            imported_series_id=item.id,
            skipped_count=skipped,
        )
        remaining = (
            item.files_no_match
            if item.status == ImportSeriesStatus.IMPORTED
            else await session.scalar(
                sa_select(sa_func.count())
                .select_from(ImportedFile)
                .where(ImportedFile.import_series_id == item.id, conflict_file())
            )
        )
        return {
            "imported_series_id": item.id,
            "series_id": item.series_id,
            "status": item.status,
            "imported_count": 0,
            "failed_count": 0,
            "skipped_count": skipped,
            "files_remaining": remaining,
        }
    require_retained_import_destination(job)
    job_id = job.id
    item_id = item.id
    from pullbox.services.import_metron_matching import native_review_source
    from pullbox.services.import_native_recovery import native_recovery_row

    native = native_review_source(job, item) and native_recovery_row(item)
    has_identified_series = (
        (item.status == ImportSeriesStatus.RECOVERY_PENDING and item.cv_id is not None)
        or (item.status == ImportSeriesStatus.IMPORTED and item.series_id is not None)
        or (native and item.series_id is not None)
    )
    if not has_identified_series:
        raise ValidationError("Choose a ComicVine match before saving recovery decisions.")

    files_result = await session.execute(
        sa_select(ImportedFile)
        .where(ImportedFile.import_series_id == item.id)
        .order_by(ImportedFile.id.asc())
        .execution_options(populate_existing=True)
    )
    files = list(files_result.scalars().all())
    active_files = [imp_file for imp_file in files if requires_orphan_issue_decision(imp_file)]
    decision_by_id = {decision.imported_file_id: decision for decision in request.decisions}
    if recorded_mylar_series(job, item) and decision_by_id.keys() - {f.id for f in active_files}:
        raise ValidationError("A file is no longer awaiting this decision. Reopen Follow-up.")

    missing_ids = [imp_file.id for imp_file in active_files if imp_file.id not in decision_by_id]
    if missing_ids:
        raise ValidationError("Every remaining file needs an assign or skip decision.")

    target_library_root_id = job.target_library_root_id or request.target_library_root_id
    if item.series_id is None and target_library_root_id is None:
        raise ValidationError("Choose a library root before completing recovery.")
    if item.series_id is None and job.target_library_root_id is None:
        job.target_library_root_id = target_library_root_id

    has_existing_import = any(imp_file.status == ImportedFileStatus.IMPORTED for imp_file in files)
    assign_count = sum(1 for decision in request.decisions if decision.action == "assign")
    already_registered = registered_mylar_series(job, item)
    if assign_count == 0 and not (has_existing_import or native or already_registered):
        raise ValidationError("Assign at least one file before completing recovery.")

    if item.series_id is not None:
        series = await session.get(Series, item.series_id)
        if series is None:
            raise ValidationError("The target library series for this recovery no longer exists.")
    else:
        if item.cv_id is None:
            raise ValidationError("Choose a ComicVine match before saving recovery decisions.")

        existing_series_id = await session.scalar(
            sa_select(Series.id).where(Series.comicvine_id == item.cv_id)
        )
        series = await series_service.add_from_comicvine(
            session,
            item.cv_id,
            library_root_id=target_library_root_id,
            search_on_add=job.search_on_add,
        )
        item.series_id = series.id
        if existing_series_id is None:
            await record_action(
                session,
                job,
                phase="import",
                action_type="series_created",
                payload=await build_series_created_action_payload(
                    session,
                    series_id=series.id,
                    import_series_id=item.id,
                ),
            )

    if native:
        from pullbox.services.import_native_orphan_recovery import apply_native_orphan_decisions

        await apply_native_orphan_decisions(session, job, item, files, request, actor_id)
    else:
        cv_id_to_issue, _, _ = await load_issue_lookup_for_series(session, series.id)
        apply_orphan_recovery_decisions(
            item=item,
            files=files,
            decisions=request.decisions,
            cv_id_to_issue=cv_id_to_issue,
        )

    await process_series_files(
        session,
        job,
        item,
        report_file_progress=progress_callback,
    )
    refreshed_job = await session.get(ImportJob, job_id)
    if refreshed_job is None:
        raise NotFoundError("ImportJob", job_id)
    refreshed_item = await session.get(ImportedSeries, item_id)
    if refreshed_item is None:
        raise NotFoundError("ImportedSeries", item_id)
    job = refreshed_job
    item = refreshed_item
    await recompute_file_counters(session, job, series_ids=[item.id])
    await recompute_series_counters(session, job)

    remaining_result = await session.execute(
        sa_select(ImportedFile)
        .where(ImportedFile.import_series_id == item.id)
        .order_by(ImportedFile.id.asc())
        .execution_options(populate_existing=True)
    )
    refreshed_files = list(remaining_result.scalars().all())
    summary_files = refreshed_files
    if native:
        # Resolved alternates have no remaining decision and must not reopen the group.
        summary_files = [
            file
            for file in refreshed_files
            if file.status
            not in {ImportedFileStatus.ALREADY_OWNED, ImportedFileStatus.DUPLICATE_FILE}
        ]
    recovery_summary = summarize_orphan_recovery_result(item=item, files=summary_files)
    if (native or already_registered) and not (
        recovery_summary["files_remaining"] or recovery_summary["imported_count"]
    ):
        item.status = (
            ImportSeriesStatus.IMPORTED if already_registered else ImportSeriesStatus.SKIPPED
        )
        recovery_summary["status"] = item.status
    await log_event(
        session,
        job.id,
        "INFO",
        "import_orphan_recovery_saved",
        message=f"Recovered unmatched series '{item.raw_series_name}'",
        imported_series_id=item.id,
        series_id=item.series_id,
        imported_count=recovery_summary["imported_count"],
        skipped_count=recovery_summary["skipped_count"],
        failed_count=recovery_summary["failed_count"],
        files_remaining=recovery_summary["files_remaining"],
    )

    return recovery_summary


def _orphaned_series_query(*, job_id: int | None = None) -> Select[ImportedSeries]:
    """Build the shared unresolved-orphan filter used by list and count queries."""
    query = (
        sa_select(ImportedSeries)
        .join(ImportJob, ImportedSeries.import_job_id == ImportJob.id)
        .where(
            active_orphan_clause(),
            ImportJob.status == ImportJobStatus.COMPLETED,
        )
    )
    if job_id is not None:
        query = query.where(ImportedSeries.import_job_id == job_id)
    return query


async def get_orphaned_series(
    session: AsyncSession,
    *,
    page: int = 1,
    page_size: int = 25,
    sort: str = "file_count_desc",
    job_id: int | None = None,
) -> tuple[list[ImportedSeries], int]:
    """Return paginated active orphaned import series from completed jobs."""
    count_q = sa_select(sa_func.count()).select_from(
        _orphaned_series_query(job_id=job_id).subquery()
    )
    total_result = await session.execute(count_q)
    total = total_result.scalar() or 0

    query = _orphaned_series_query(job_id=job_id)
    if sort == "series_name_asc":
        query = query.order_by(ImportedSeries.raw_series_name.asc())
    elif sort == "date_found_desc":
        query = query.order_by(ImportedSeries.created_at.desc())
    else:
        query = query.order_by(
            ImportedSeries.files_no_match.desc(),
            ImportedSeries.file_count.desc(),
        )

    offset = (page - 1) * page_size
    result = await session.execute(query.offset(offset).limit(page_size))
    return list(result.scalars().all()), total


async def get_orphaned_count(session: AsyncSession, *, job_id: int | None = None) -> int:
    """Return total count of active orphaned series from completed jobs."""
    count_q = sa_select(sa_func.count()).select_from(
        _orphaned_series_query(job_id=job_id).subquery()
    )
    result = await session.execute(count_q)
    return result.scalar() or 0


async def assign_cv_to_orphan(
    session: AsyncSession,
    imported_series_id: int,
    cv_id: int,
    *,
    metadata_service: MetadataServiceLike,
    log_event: ImportEventLogger,
) -> ImportedSeries:
    """Persist a chosen ComicVine series on an orphaned row and start recovery."""
    item = await session.get(ImportedSeries, imported_series_id)
    if item is None:
        raise NotFoundError("ImportedSeries", imported_series_id)

    if item.status == ImportSeriesStatus.SKIPPED:
        raise ValidationError("Dismissed unmatched rows cannot be recovered.")

    if item.status == ImportSeriesStatus.IMPORTED and int(item.files_no_match or 0) > 0:
        raise ValidationError(
            "This queue item already knows its series. "
            "Open recovery directly to finish file decisions."
        )

    if item.files_imported > 0:
        raise ValidationError(
            "This unmatched group already imported files and cannot change series matches."
        )

    if isinstance(item.diagnostics.get("metron_import"), dict):
        raise ValidationError(
            "This group has an embedded native identity. Choose its verified library series "
            "or correct the source metadata instead of replacing it with a ComicVine match."
        )
    native_choice = None
    if item.diagnostics.get("manual_library_series"):
        from pullbox.services.import_library_selection import library_selection_context

        job, _, scope = await library_selection_context(
            session, item.import_job_id, item.id, 0, follow_up=True
        )
        native_choice = (scope, job.progress_revision)

    try:
        metadata = await metadata_service.get_series_metadata(cv_id)
        if native_choice is not None:
            job, _, current = await library_selection_context(
                session, item.import_job_id, item.id, 0, follow_up=True
            )
            if current != native_choice[0]:
                raise ValidationError("This group changed during search. Reopen Find series.")
            claimed = await session.scalar(
                update(ImportJob)
                .where(
                    ImportJob.id == job.id,
                    ImportJob.status == ImportJobStatus.COMPLETED,
                    ImportJob.control_request == ImportControlRequest.NONE,
                    ImportJob.archived_at.is_(None),
                    ImportJob.progress_revision == native_choice[1],
                )
                .values(progress_revision=ImportJob.progress_revision + 1)
                .returning(ImportJob.id)
            )
            if claimed is None:
                raise ValidationError("This group changed during search. Reopen Find series.")
            item.series_id = None
            item.cv_match_method = "user_override"
            item.cv_match_score = None
            item.diagnostics = {
                key: value
                for key, value in item.diagnostics.items()
                if key not in {"manual_library_series", "existing_series_id", "duplicate_reason"}
            }
            item.diagnostics = {**item.diagnostics, "kind": "orphan_recovery"}
        item.status = ImportSeriesStatus.RECOVERY_PENDING
        item.cv_id = cv_id
        item.cv_title = metadata.title
        item.cv_year = metadata.year_start
        item.cv_publisher = metadata.publisher
        item.cv_issue_count = metadata.issue_count
        item.cv_url = metadata.comicvine_url
        item.user_selected_cv_id = cv_id
        await session.flush()

        await log_event(
            session,
            item.import_job_id,
            "INFO",
            "import_orphan_recovery_started",
            message=f"Orphan '{item.raw_series_name}' assigned CV {cv_id} for recovery",
            imported_series_id=imported_series_id,
            cv_id=cv_id,
            cv_title=metadata.title,
        )
        return item

    except Exception:
        await log_event(
            session,
            item.import_job_id,
            "ERROR",
            "import_orphan_assign_failed",
            message=f"Failed to assign CV {cv_id} to '{item.raw_series_name}'",
            imported_series_id=imported_series_id,
            cv_id=cv_id,
        )
        raise


async def dismiss_orphan(
    session: AsyncSession,
    imported_series_id: int,
    *,
    log_event: ImportEventLogger,
) -> None:
    """Mark an unresolved orphan as skipped so it no longer appears."""
    item = await session.get(ImportedSeries, imported_series_id)
    if item is None:
        raise NotFoundError("ImportedSeries", imported_series_id)

    if item.status == ImportSeriesStatus.IMPORTED and int(item.files_no_match or 0) > 0:
        job = await session.get(ImportJob, item.import_job_id)
        if job is None:
            raise NotFoundError("ImportJob", item.import_job_id)

        result = await session.execute(
            sa_select(ImportedFile).where(
                ImportedFile.import_series_id == imported_series_id,
                ImportedFile.status == ImportedFileStatus.NO_MATCH,
            )
        )
        skipped_files = list(result.scalars().all())
        for imp_file in skipped_files:
            imp_file.status = ImportedFileStatus.SKIPPED
            imp_file.matched_issue_id = None
            imp_file.matched_issue_cv_id = None
            imp_file.match_confidence = None
            imp_file.match_method = "orphan_recovery_skip"
            imp_file.error_message = None
            imp_file.diagnostics = {
                **dict(imp_file.diagnostics or {}),
                "kind": "orphan_recovery",
                "resolution": "skipped",
            }

        await recompute_file_counters(session, job, series_ids=[item.id])
        await recompute_series_counters(session, job)
        await session.flush()

        await log_event(
            session,
            item.import_job_id,
            "INFO",
            "import_orphan_dismissed",
            message=f"Dismissed unresolved files for '{item.raw_series_name}'",
            imported_series_id=imported_series_id,
            skipped_file_count=len(skipped_files),
        )
        return

    item.status = ImportSeriesStatus.SKIPPED
    await session.flush()

    await log_event(
        session,
        item.import_job_id,
        "INFO",
        "import_orphan_dismissed",
        message=f"Orphan '{item.raw_series_name}' dismissed",
        imported_series_id=imported_series_id,
    )


async def retry_failed_series(
    session: AsyncSession,
    job_id: int,
    *,
    log_event: ImportEventLogger,
    file_ids: Sequence[int] | None = None,
) -> tuple[ImportJob, int]:
    """Reset failed import rows/files for re-execution."""
    job = await session.get(ImportJob, job_id)
    if job is None:
        raise NotFoundError("ImportJob", job_id)

    if not allows_terminal_import_recovery(job):
        raise ValidationError(
            "Job must have a COMPLETED canonical import with no pending control or rollback "
            f"work to retry (current: {job.status})"
        )

    require_retained_import_destination(job)

    normalized_file_ids = (
        tuple(sorted({int(file_id) for file_id in file_ids})) if file_ids is not None else None
    )
    source_recheck = await prepare_retryable_failed_sources_for_retry(
        session,
        job,
        file_ids=normalized_file_ids,
    )
    repaired_series_ids: set[int] = set()
    prepared_target_series_ids: set[int] = set()
    normalized_series_count = 0
    if normalized_file_ids is None:
        (
            repaired_series_ids,
            prepared_target_series_ids,
            normalized_series_count,
        ) = await _prepare_terminal_follow_up(
            session,
            job,
        )
        if repaired_series_ids:
            await log_event(
                session,
                job_id,
                "INFO",
                "import_terminal_follow_up_prepared",
                message=(
                    "Restored successful outcomes and moved unresolved identities to Follow-up."
                ),
                repaired_series_count=normalized_series_count,
                affected_series_count=len(repaired_series_ids),
                retry_series_count=len(prepared_target_series_ids),
            )

    identity_blocked_count = 0
    if normalized_file_ids is None:
        result = await session.execute(
            sa_select(ImportedSeries).where(
                ImportedSeries.import_job_id == job_id,
                ImportedSeries.status == ImportSeriesStatus.FAILED,
            )
        )
        failed_items = list(result.scalars().all())
        eligible_failed_items = [
            item
            for item in failed_items
            if not (
                item.cv_id is None
                and item.user_selected_cv_id is None
                and dict(item.diagnostics or {}).get("reason") == "trusted_source_identity_conflict"
            )
        ]
        identity_blocked_count = len(failed_items) - len(eligible_failed_items)
        failed_items = eligible_failed_items

        failed_file_result = await session.execute(
            sa_select(ImportedSeries, ImportedFile)
            .join(ImportedFile, ImportedFile.import_series_id == ImportedSeries.id)
            .where(
                ImportedSeries.import_job_id == job_id,
                ImportedSeries.status.in_(
                    [
                        ImportSeriesStatus.DUPLICATE,
                        ImportSeriesStatus.IMPORTED,
                    ]
                ),
                ImportedFile.status == ImportedFileStatus.FAILED,
            )
        )
        failed_file_items = [
            item
            for item, imp_file in failed_file_result.all()
            if not isinstance(dict(imp_file.diagnostics or {}).get("source_revalidation"), dict)
        ]
        retry_items_by_id = {item.id: item for item in [*failed_items, *failed_file_items]}
        if prepared_target_series_ids:
            prepared_items = await session.scalars(
                sa_select(ImportedSeries).where(ImportedSeries.id.in_(prepared_target_series_ids))
            )
            retry_items_by_id.update({item.id: item for item in prepared_items})
    else:
        scoped_items = await session.execute(
            sa_select(ImportedSeries, ImportedFile)
            .join(ImportedFile, ImportedFile.import_series_id == ImportedSeries.id)
            .where(
                ImportedSeries.import_job_id == job_id,
                ImportedFile.id.in_(normalized_file_ids),
                ImportedFile.status == ImportedFileStatus.FAILED,
                ImportedFile.diagnostics["source_recheck"]["ready_for_retry"]
                .as_boolean()
                .is_(True),
            )
        )
        retry_items_by_id = {item.id: item for item, _imp_file in scoped_items.all()}
    retry_items = list(retry_items_by_id.values())

    if not retry_items:
        if repaired_series_ids:
            await session.flush()
            return job, 0
        if identity_blocked_count:
            raise ValidationError(
                "These series still need identity review. Open Follow-up and use "
                "Recover known series when available, or review their remaining conflicts."
            )
        if source_recheck["files_checked"] > 0:
            await session.flush()
            await log_event(
                session,
                job_id,
                "WARNING",
                "import_retry_failed_source_revalidation_blocked",
                message="No failed files passed source revalidation",
                source_files_checked=source_recheck["files_checked"],
                source_files_blocked=source_recheck["blocked_files"],
            )
            return job, 0
        raise ValidationError("No failed series or files to retry")

    retry_series_ids = [item.id for item in retry_items]
    for item in retry_items:
        if item.status in {
            ImportSeriesStatus.FAILED,
            ImportSeriesStatus.IMPORTED,
            ImportSeriesStatus.RECOVERY_PENDING,
        }:
            item.status = ImportSeriesStatus.CONFIRMED
        item.error_message = None

    failed_files_query = sa_select(ImportedFile).where(
        ImportedFile.import_series_id.in_(retry_series_ids),
        ImportedFile.status == ImportedFileStatus.FAILED,
    )
    if normalized_file_ids is not None:
        failed_files_query = failed_files_query.where(ImportedFile.id.in_(normalized_file_ids))
    failed_files_result = await session.execute(failed_files_query)
    failed_files = [
        imp_file
        for imp_file in failed_files_result.scalars().all()
        if not isinstance(dict(imp_file.diagnostics or {}).get("source_revalidation"), dict)
    ]
    for imp_file in failed_files:
        imp_file.status = ImportedFileStatus.CONFIRMED
        imp_file.include_in_import = True
        imp_file.error_message = None

    retry_file_query = sa_select(ImportedFile).where(
        ImportedFile.import_series_id.in_(retry_series_ids),
        ImportedFile.status.in_([ImportedFileStatus.MATCHED, ImportedFileStatus.CONFIRMED]),
    )
    if normalized_file_ids is not None:
        retry_file_query = retry_file_query.where(ImportedFile.id.in_(normalized_file_ids))
    retry_file_result = await session.execute(retry_file_query)
    repaired_target_count = 0
    for imp_file in retry_file_result.scalars().all():
        had_summary = isinstance(dict(imp_file.diagnostics or {}).get("target_issue_summary"), dict)
        if ensure_target_issue_summary_for_import_file(imp_file):
            if not had_summary and isinstance(
                dict(imp_file.diagnostics or {}).get("target_issue_summary"), dict
            ):
                repaired_target_count += 1
            continue
        imp_file.status = ImportedFileStatus.NO_MATCH
        imp_file.include_in_import = False

    count = len(retry_items)
    job.status = ImportJobStatus.IMPORTING
    await recompute_file_counters(session, job, series_ids=retry_series_ids)
    await recompute_series_counters(session, job)
    await session.flush()

    await log_event(
        session,
        job_id,
        "INFO",
        "import_retry_failed_started",
        message=f"Retrying {count} failed import item{'s' if count != 1 else ''}",
        retry_count=count,
        retry_file_count=len(failed_files),
        repaired_target_count=repaired_target_count,
    )

    return job, count
