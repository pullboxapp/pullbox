"""Recovery candidates and separately reviewed choices for completed folder imports."""

import hashlib
from datetime import UTC, datetime
from typing import Any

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
from pullbox.models.issue import Issue
from pullbox.models.series import Series
from pullbox.schemas.api_imports import (
    ConfirmFollowUpIssue,
    ConfirmFollowUpSeries,
    FileRecord,
    FollowUpIssueRequest,
    FollowUpSeriesRequest,
    ImportReview,
    SeriesRecord,
)
from pullbox.services import api_import_matches as matches
from pullbox.services import api_import_review as review
from pullbox.services import api_imports as workspace
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.import_deferred_recovery import protected_file
from pullbox.services.import_library_selection import (
    has_compiled_series_choice,
    library_series_identity,
    native_follow_up_target,
)
from pullbox.services.import_native_issue_choices import native_issue_query, native_review_context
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


async def require_group(
    session: AsyncSession, job: ImportJob, series_id: int, *, lock: bool = False
) -> ImportedSeries:
    group = await session.get(ImportedSeries, series_id, with_for_update=lock)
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
    check_source_holds(file)
    if not workspace.unmatched_file(file) or protected_file(file, group, allow_native=True):
        raise PullboxError(
            "Review the file's existing selection or match in Import Follow-up first.",
            "IMPORT_SOURCE_HELD",
            409,
        )


def check_source_holds(file: ImportedFile) -> None:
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


async def verified_owner(session: AsyncSession, group: ImportedSeries) -> int | None:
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
    group = await require_group(session, job, series_id)
    if group.status not in {
        ImportSeriesStatus.NO_MATCH,
        ImportSeriesStatus.RECOVERY_PENDING,
        ImportSeriesStatus.DUPLICATE,
    }:
        raise _unavailable()
    owner = await verified_owner(session, group)
    if group.status == ImportSeriesStatus.DUPLICATE and owner is None:
        raise _unavailable()
    await _members(session, group, lock=False, capture=False)
    return group, owner


async def _members(
    session: AsyncSession, group: ImportedSeries, *, lock: bool, capture: bool
) -> tuple[int, str]:
    query = select(ImportedFile).where(ImportedFile.import_series_id == group.id)
    if capture:
        query = query.order_by(ImportedFile.id)
    if lock:
        query = query.with_for_update()
    files = await session.stream_scalars(query.execution_options(yield_per=100))
    pending = 0
    digest = hashlib.sha256()
    try:
        async for file in files:
            # Skipped siblings are part of the reviewed group but never affected by the choice.
            if capture:
                digest.update(review.row_digest(file).encode())
            if (
                file.status == ImportedFileStatus.SKIPPED
                and file.import_job_id == group.import_job_id
            ):
                continue
            _check_file(file, group)
            pending += 1
    finally:
        await files.close()
    if not pending:
        raise _unavailable()
    return pending, digest.hexdigest()


async def _series_review(
    session: AsyncSession,
    job_id: int,
    series_id: int,
    key: ApiPrincipal,
    request: FollowUpSeriesRequest,
    *,
    confirmation: str | None,
) -> tuple[ImportReview, dict[str, Any], ImportJob, ImportedSeries]:
    lock = confirmation is not None
    job = await review.review_job(session, job_id, lock=lock)
    group = await require_group(session, job, series_id, lock=lock)
    if (
        group.status != ImportSeriesStatus.NO_MATCH
        or group.series_id is not None
        or group.selected_for_import
        or "manual_library_series" in group.diagnostics
    ):
        raise _unavailable()
    owner = await verified_owner(session, group)
    if owner is not None and request.library_series_id != owner:
        raise _unverified()
    count, members = await _members(session, group, lock=lock, capture=True)
    decision = ImportReview(
        job_id=job.id,
        action="match_series",
        series=(await workspace.series_records(session, job, [group]))[0],
        effect="Save this series for Follow-up only. Review issues and recover files separately.",
        selected=None,
        affected_files=count,
        confirmation="",
    )
    scope = await matches.prepare_series(
        session, job, request.library_series_id, decision, key.user_id, lock=lock, follow_up=True
    )
    review.bind_review(
        key,
        decision,
        [review.row_digest(job), review.row_digest(group), members, review.revision(scope)],
        confirmation,
        salt="api-v2-import-follow-up-series",
    )
    return decision, scope, job, group


async def preview_series(
    session: AsyncSession,
    job_id: int,
    series_id: int,
    key: ApiPrincipal,
    request: FollowUpSeriesRequest,
) -> ImportReview:
    decision, *_ = await _series_review(session, job_id, series_id, key, request, confirmation=None)
    return decision


async def confirm_series(
    session: AsyncSession,
    job_id: int,
    series_id: int,
    key: ApiPrincipal,
    request: ConfirmFollowUpSeries,
) -> SeriesRecord:
    decision, scope, job, group = await _series_review(
        session, job_id, series_id, key, request, confirmation=request.confirmation
    )
    await matches.apply(session, decision, scope, key.user_id, follow_up=True)
    job.updated_at = datetime.now(UTC)
    await session.flush()
    return (await workspace.series_records(session, job, [group]))[0]


async def file_context(
    session: AsyncSession, job_id: int, file_id: int, *, lock: bool = False
) -> tuple[ImportedSeries, ImportedFile, Series, IdentityNamespace, bool]:
    job = await review.review_job(session, job_id, lock=lock)
    file = await session.get(ImportedFile, file_id, with_for_update=lock)
    if not file or file.import_job_id != job.id:
        raise NotFoundError("ImportedFile", file_id)
    group = await require_group(session, job, file.import_series_id, lock=lock)
    _check_file(file, group)
    if not group.series_id:
        raise PullboxError(
            "Choose a verified series in Import Follow-up before reviewing issues.",
            "IMPORT_SERIES_REQUIRED",
            409,
        )
    if await verified_owner(session, group) != group.series_id:
        raise _unverified()
    try:
        _, _, _, series, namespace = await native_review_context(
            session, job.id, file.id, follow_up=True
        )
    except ValidationError as exc:
        raise _unavailable() from exc
    both = bool(group.diagnostics.get("manual_library_series")) or has_compiled_series_choice(file)
    return group, file, series, namespace, both


async def _issue_review(
    session: AsyncSession,
    job_id: int,
    file_id: int,
    key: ApiPrincipal,
    request: FollowUpIssueRequest,
    *,
    confirmation: str | None,
) -> tuple[ImportReview, dict[str, Any], ImportJob, ImportedSeries, ImportedFile]:
    lock = confirmation is not None
    group, file, series, namespace, both = await file_context(session, job_id, file_id, lock=lock)
    job = await workspace.require_job(session, job_id)
    decision = ImportReview(
        job_id=job_id,
        action="match_file",
        series=(await workspace.series_records(session, job, [group]))[0],
        file=(await workspace.file_records(session, job, [file], [group]))[0],
        effect="Save the match. Leave the file unselected for a separate recovery review.",
        selected=False,
        affected_files=1,
        confirmation="",
    )
    scope = await matches.prepare_issue(
        session, job, request.library_issue_id, decision, key.user_id, lock=lock, follow_up=True
    )
    # An explicit ID must be in the same verified catalog as the candidate list.
    candidates = native_issue_query(series.id, namespace, "", include_other_native=both)
    if not await session.scalar(candidates.where(Issue.id == request.library_issue_id)):
        raise review.conflict()
    review.bind_review(
        key,
        decision,
        [
            review.row_digest(job),
            review.row_digest(group),
            review.row_digest(file),
            review.revision(scope),
        ],
        confirmation,
        salt="api-v2-import-follow-up-issue",
    )
    return decision, scope, job, group, file


async def preview_issue(
    session: AsyncSession,
    job_id: int,
    file_id: int,
    key: ApiPrincipal,
    request: FollowUpIssueRequest,
) -> ImportReview:
    decision, *_ = await _issue_review(session, job_id, file_id, key, request, confirmation=None)
    return decision


async def confirm_issue(
    session: AsyncSession,
    job_id: int,
    file_id: int,
    key: ApiPrincipal,
    request: ConfirmFollowUpIssue,
) -> FileRecord:
    decision, scope, job, group, file = await _issue_review(
        session, job_id, file_id, key, request, confirmation=request.confirmation
    )
    await matches.apply(session, decision, scope, key.user_id, follow_up=True)
    job.updated_at = datetime.now(UTC)
    await session.flush()
    return (await workspace.file_records(session, job, [file], [group]))[0]
