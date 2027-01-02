"""Check staged Follow-up decisions against saved evidence, never the filesystem."""

from pathlib import PurePath

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError, PullboxError, ValidationError
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportFileHandlingMode,
    ImportJob,
)
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryRoot
from pullbox.models.series import Series
from pullbox.schemas.api_imports import RecoveryBlock, RecoveryReadiness
from pullbox.services import api_import_candidates as candidates
from pullbox.services import api_import_follow_up as recovery
from pullbox.services import api_import_matches as matches
from pullbox.services.api_imports import require_job
from pullbox.services.import_history_scope import pending_issue_choice
from pullbox.services.import_metron_matching import revalidate_metron_import_target
from pullbox.services.import_native_issue_choices import native_review_context
from pullbox.services.import_orphans import ORPHAN_DECISION_STATUSES


async def _other_decisions(session: AsyncSession, file: ImportedFile) -> int:
    # Mirror requires_orphan_issue_decision without loading the whole group into memory.
    return int(
        await session.scalar(
            select(func.count(ImportedFile.id)).where(
                ImportedFile.import_job_id == file.import_job_id,
                ImportedFile.import_series_id == file.import_series_id,
                ImportedFile.id != file.id,
                or_(
                    ImportedFile.status.in_(ORPHAN_DECISION_STATUSES),
                    and_(
                        ImportedFile.status == ImportedFileStatus.FAILED,
                        ImportedFile.diagnostics["source_revalidation"]["code"].as_string()
                        == "source_identity_changed",
                    ),
                ),
            )
        )
        or 0
    )


async def _destination(session: AsyncSession, job: ImportJob, file: ImportedFile) -> bool:
    roots = select(LibraryRoot.path).where(LibraryRoot.enabled.is_(True))
    if job.file_handling_mode == ImportFileHandlingMode.MANAGED_COPY:
        return bool(
            await session.scalar(
                roots.where(
                    LibraryRoot.id == job.target_library_root_id,
                    LibraryRoot.allow_managed_writes.is_(True),
                )
            )
        )
    # This only checks the configured path boundary. Real paths and symlinks must
    # still be verified at recovery time, never resolved during a read-only GET.
    source = PurePath(file.file_path)
    if not source.is_absolute() or ".." in source.parts:
        return False
    paths = await session.scalars(roots.where(LibraryRoot.allow_referenced_registrations.is_(True)))
    return any(PurePath(path) in source.parents for path in paths)


async def _check(
    session: AsyncSession, job: ImportJob, group: ImportedSeries, file: ImportedFile
) -> tuple[RecoveryBlock | None, str]:
    if job.archived_at is not None:
        return "archived", "Restore this import in Import History before reviewing recovery."
    try:
        await recovery.require_group(session, job, group.id)
        recovery.check_source_holds(file)
    except PullboxError as exc:
        if exc.code == "IMPORT_DESTINATION_REMOVED":
            return "destination_removed", "Start a new import with an enabled library root."
        if exc.code == "IMPORT_SAFETY_REVIEW":
            return "safety_review", "Review the archive safety hold in Import Follow-up."
        if exc.code == "IMPORT_SOURCE_RECHECK":
            return "source_recheck", "Resolve source verification in Import Follow-up."
        return "job_unavailable", "Check Import History for holds, rollback or pending work."
    if file.conflict_group_id or file.duplicate_group_id or file.duplicate_of_file_id:
        return "file_conflict", "Resolve the conflicting file choices in Import Follow-up."
    if not await _destination(session, job, file):
        return (
            "destination_unavailable",
            "Check the enabled library root and its import permissions.",
        )
    if not group.series_id:
        return "series_unverified", "Check the saved series link in Import Follow-up."
    try:
        if await recovery.verified_owner(session, group) != group.series_id:
            return "series_unverified", "Review the linked series under Metadata Sources."
        _, _, _, series, _ = await native_review_context(session, job.id, file.id, follow_up=True)
    except PullboxError:
        return "series_unverified", "Review the series and its provider links in Import Follow-up."
    if matches.series_block(group, series):
        return "series_identity_conflict", "Check the linked Comic Vine series in Metadata Sources."
    return await _issue_check(session, group, file, series)


async def _issue_check(
    session: AsyncSession, group: ImportedSeries, file: ImportedFile, series: Series
) -> tuple[RecoveryBlock | None, str]:
    issue = await session.get(Issue, file.matched_issue_id) if file.matched_issue_id else None
    if not issue:
        return "issue_missing", "The saved issue no longer exists. Review the file in Pullbox."
    details = file.diagnostics or {}
    assignment = details.get("manual_file_assignment")
    if (
        issue.series_id != series.id
        or file.matched_issue_cv_id != issue.comicvine_id
        or file.match_method not in {"metron_id", "gcd_id", "library_review"}
        or not isinstance(assignment, dict)
        or assignment.get("target_series_id") != group.id
        or assignment.get("target_issue_id") != issue.id
        or assignment.get("target_issue_cv_id") != issue.comicvine_id
    ):
        return "issue_identity_conflict", "Check the saved assignment and issue provider links."
    summary = details.get("target_issue_summary")
    if not file.source_signature or not isinstance(summary, dict):
        return "source_evidence_missing", "Recheck the source file in Import Follow-up."
    if summary.get("issue_number_text") != issue.effective_issue_number_text:
        return "issue_number_conflict", "The issue number changed. Review the issue in Pullbox."
    candidate = (await candidates.issue_candidates(session, group, file, series, [issue]))[0]
    if candidate.blocked_reason:
        return (
            candidate.blocked_reason,
            candidate.message or "Review the match in Import Follow-up.",
        )
    proof = details.get("reviewed_library_issue")
    if isinstance(proof, dict) and (
        proof.get("source_signature") != file.source_signature
        or proof.get("source_path") != file.file_path
    ):
        return (
            "source_changed",
            "Saved source evidence changed. Recheck the file in Import Follow-up.",
        )
    try:
        await revalidate_metron_import_target(session, file, issue)
    except ValidationError:
        return (
            "issue_identity_conflict",
            "Review the saved source evidence and issue provider links.",
        )
    return None, "Review recovery in Pullbox. The source file has not been checked."


async def check(session: AsyncSession, job_id: int, file_id: int) -> RecoveryReadiness:
    job = await require_job(session, job_id)
    row = (
        await session.execute(
            select(ImportedFile, ImportedSeries, pending_issue_choice())
            .join(ImportedSeries, ImportedSeries.id == ImportedFile.import_series_id)
            .where(
                ImportedFile.id == file_id,
                ImportedFile.import_job_id == job_id,
                ImportedSeries.import_job_id == job_id,
            )
        )
    ).first()
    if not row:
        raise NotFoundError("Import file", file_id)
    file, group, pending = row
    if not pending:
        raise PullboxError(
            "Choose a verified issue in Follow-up before checking recovery readiness.",
            "IMPORT_RECOVERY_NOT_STAGED",
            409,
        )
    reason, message = await _check(session, job, group, file)
    return RecoveryReadiness(
        job_id=job.id,
        series_id=group.id,
        file_id=file.id,
        library_series_id=group.series_id,
        library_issue_id=file.matched_issue_id,
        handling=job.file_handling_mode,
        other_files_to_review=await _other_decisions(session, file),
        ready_for_review=reason is None,
        blocked_reason=reason,
        message=message,
    )
