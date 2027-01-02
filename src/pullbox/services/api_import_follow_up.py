"""Read-only recovery choices for completed folder imports, never Review approvals."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError, PullboxError, ValidationError
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportJob,
    ImportJobStatus,
    ImportSeriesStatus,
    ImportSourceType,
)
from pullbox.models.series import Series
from pullbox.services import api_imports as workspace
from pullbox.services.import_deferred_recovery import protected_file
from pullbox.services.import_library_selection import (
    has_compiled_series_choice,
    library_series_identity,
    native_follow_up_target,
)
from pullbox.services.import_native_issue_choices import native_review_context
from pullbox.services.import_retry_helpers import require_retained_import_destination
from pullbox.services.import_terminal_recovery import allows_terminal_import_recovery
from pullbox.services.import_workflow_state import deferred_recovery_scope


def _unavailable() -> PullboxError:
    return PullboxError(
        "Use an active Follow-up item from a completed import. Check Import History.",
        "IMPORT_FOLLOW_UP_UNAVAILABLE",
        409,
    )


def _unverified() -> PullboxError:
    return PullboxError(
        "The saved series links have changed or are unverified. Check Metadata Sources.",
        "IMPORT_SERIES_UNVERIFIED",
        409,
    )


async def _group(session: AsyncSession, job: ImportJob, series_id: int) -> ImportedSeries:
    group = await session.get(ImportedSeries, series_id)
    if not group or group.import_job_id != job.id:
        raise NotFoundError("ImportedSeries", series_id)
    snapshot = job.progress_snapshot or {}
    if (
        job.status != ImportJobStatus.COMPLETED
        or not allows_terminal_import_recovery(job)
        or deferred_recovery_scope(job) is not None
        or job.story_arc_placement_followup_pending
        or snapshot.get("phase") in {"rollback", "story_arc_placements"}
        or snapshot.get("pause_reason") in {"restored_backup", "startup_recovery"}
        or snapshot.get("clean_library_adoption")
        or group.diagnostics.get("rematch_pending")
    ):
        raise _unavailable()
    if job.source_type != ImportSourceType.FILESYSTEM or group.user_selected_cv_id is not None:
        raise PullboxError(
            "Use Import Follow-up in Pullbox for Mylar or Comic Vine decisions.",
            "IMPORT_SOURCE_UNSUPPORTED",
            409,
        )
    try:
        require_retained_import_destination(job)
    except ValidationError as exc:
        raise PullboxError(
            "The destination was removed. Start a new import with an enabled library root.",
            "IMPORT_DESTINATION_REMOVED",
            409,
        ) from exc
    return group


def _check_file(file: ImportedFile, group: ImportedSeries) -> None:
    if file.import_job_id != group.import_job_id or file.import_series_id != group.id:
        raise _unavailable()
    if file.status not in {
        ImportedFileStatus.NO_MATCH,
        ImportedFileStatus.SAFETY_BLOCKED,
        ImportedFileStatus.FAILED,
        ImportedFileStatus.CONFLICT,
    }:
        raise _unavailable()
    details = file.diagnostics or {}
    if file.status == ImportedFileStatus.SAFETY_BLOCKED or any(
        details.get(key) for key in ("safety_review", "safety_block", "safety_exception")
    ):
        raise PullboxError(
            "Check the archive safety decision in Pullbox before reviewing matches.",
            "IMPORT_SAFETY_REVIEW",
            409,
        )
    if details.get("source_revalidation") or (details.get("review_source_action") or {}).get(
        "state"
    ) in {"pending", "matching"}:
        raise PullboxError(
            "Source verification is unresolved. Check the source file in Import Follow-up.",
            "IMPORT_SOURCE_RECHECK",
            409,
        )
    if not workspace.unmatched_file(file) or protected_file(file, group, allow_native=True):
        raise PullboxError(
            "Review the file's existing selection or match in Import Follow-up first.",
            "IMPORT_SOURCE_HELD",
            409,
        )


async def _verified_owner(session: AsyncSession, group: ImportedSeries) -> int | None:
    """Never broaden an exact or previously selected series into a title search."""
    owner_id = group.series_id
    if "metron_import" in group.diagnostics:
        target = await native_follow_up_target(session, group)
        if target.review_series_id is not None:
            raise _unverified()
        if target.preview:
            raise PullboxError(
                "The identified series is not in the library. Review Add Series in Pullbox.",
                "IMPORT_SERIES_MISSING",
                409,
            )
        if not target.owner or (owner_id is not None and owner_id != target.owner.id):
            raise PullboxError(
                "Series IDs are missing or conflicting. Check the source metadata.",
                "IMPORT_SERIES_CONFLICT",
                409,
            )
        owner_id = target.owner.id
    if "manual_library_series" in group.diagnostics:
        series = await session.get(Series, group.series_id) if group.series_id else None
        if not series:
            raise _unverified()
        try:
            identity = await library_series_identity(session, series)
        except ValidationError as exc:
            raise _unverified() from exc
        if identity != group.diagnostics["manual_library_series"]:
            raise _unverified()
    elif "metron_import" not in group.diagnostics and owner_id is not None:
        raise _unverified()
    return owner_id


async def series_context(
    session: AsyncSession, job_id: int, series_id: int
) -> tuple[ImportedSeries, int | None]:
    job = await workspace.require_job(session, job_id)
    group = await _group(session, job, series_id)
    if group.status not in {
        ImportSeriesStatus.NO_MATCH,
        ImportSeriesStatus.RECOVERY_PENDING,
        ImportSeriesStatus.DUPLICATE,
    }:
        raise _unavailable()
    owner = await _verified_owner(session, group)
    if group.status == ImportSeriesStatus.DUPLICATE and owner is None:
        raise _unavailable()
    # No approval scope is needed. Stream member checks without building a signed manifest.
    files = await session.stream_scalars(
        select(ImportedFile)
        .where(ImportedFile.import_series_id == group.id)
        .execution_options(yield_per=100)
    )
    pending = False
    try:
        async for file in files:
            if file.status == ImportedFileStatus.SKIPPED and file.import_job_id == job.id:
                continue
            _check_file(file, group)
            pending = True
    finally:
        await files.close()
    if not pending:
        raise _unavailable()
    return group, owner


async def file_context(
    session: AsyncSession, job_id: int, file_id: int
) -> tuple[ImportedSeries, ImportedFile, Series, IdentityNamespace, bool]:
    job = await workspace.require_job(session, job_id)
    file = await session.get(ImportedFile, file_id)
    if not file or file.import_job_id != job.id:
        raise NotFoundError("ImportedFile", file_id)
    group = await _group(session, job, file.import_series_id)
    _check_file(file, group)
    if not group.series_id:
        raise PullboxError(
            "Choose a verified series in Import Follow-up before reviewing issues.",
            "IMPORT_SERIES_REQUIRED",
            409,
        )
    if await _verified_owner(session, group) != group.series_id:
        raise _unverified()
    try:
        _, _, _, series, namespace = await native_review_context(
            session, job.id, file.id, follow_up=True
        )
    except ValidationError as exc:
        raise _unavailable() from exc
    both = bool(group.diagnostics.get("manual_library_series")) or has_compiled_series_choice(file)
    return group, file, series, namespace, both
