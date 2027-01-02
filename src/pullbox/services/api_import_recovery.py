"""Approve a single staged native Follow-up match without resubmitting the import."""

import asyncio
import os
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.composition.services import build_import_control_service
from pullbox.core.archive_format import archive_format
from pullbox.core.exceptions import NotFoundError, PullboxError
from pullbox.core.file_safety import (
    get_archive_size_limit_bytes,
    is_dangerous_file_blocking_enabled,
    run_safety_checks,
)
from pullbox.core.library_file_ownership import (
    build_file_identity_signature,
    build_managed_placement_signature,
    resolve_referenced_library_root,
    validate_file_identity_signature,
)
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportFileHandlingMode,
    ImportJob,
)
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile, LibraryRoot
from pullbox.models.series import Series
from pullbox.models.story_arc_import import ImportedStoryArcEntry
from pullbox.schemas.api_imports import ConfirmRecovery, ImportReview, RecoveryPreview
from pullbox.schemas.import_job import OrphanRecoveryDecision, RecoverOrphanRequest
from pullbox.services import api_import_execution as execution
from pullbox.services import api_import_follow_up as follow_up
from pullbox.services import api_import_matches as matches
from pullbox.services import api_import_readiness as readiness
from pullbox.services import api_import_review as review
from pullbox.services import api_imports as workspace
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.import_file_preparation import build_comicinfo_payload_for_issue
from pullbox.services.import_metron_matching import native_review_source
from pullbox.services.import_native_recovery import native_recovery_row
from pullbox.services.import_review_scope import sign_review_scope
from pullbox.services.import_runtime_settings import resolve_import_file_extensions


def _verify_source(
    source: Path,
    path: Path,
    destination: Path,
    expected: dict[str, object],
    size: int,
    managed: bool,
    normalize: bool,
    block_dangerous: bool,
    limit: int,
) -> tuple[str, bool]:
    if (
        not source.is_absolute()
        or not path.is_absolute()
        or ".." in path.parts
        or source not in path.parents
        or path.is_symlink()
        or source.resolve(strict=True) not in path.resolve(strict=True).parents
        or not destination.is_absolute()
        or not destination.is_dir()
        or (managed and not os.access(destination, os.W_OK | os.X_OK))
    ):
        raise review.conflict()
    root = destination.resolve(strict=True)
    stat = root.stat()
    identity = build_file_identity_signature(path)
    validate_file_identity_signature(expected, identity)
    if size != identity["size"]:
        raise review.conflict()
    run_safety_checks(path, block_dangerous=block_dangerous, max_archive_size=limit)
    conversion = normalize and (path.suffix.lower() != ".cbz" or archive_format(path) != "cbz")
    # Scan signatures are stat-only. Bind the bytes as well, even if mtime is preserved.
    proof = build_managed_placement_signature(path)
    validate_file_identity_signature(expected, proof)
    return review.revision(
        proof, root, stat.st_dev, stat.st_ino, block_dangerous, limit
    ), conversion


async def _effects(
    session: AsyncSession, job: ImportJob, file: ImportedFile, *, lock: bool
) -> tuple[int, str, bool]:
    details = file.diagnostics or {}
    metadata = details.get("source_metadata")
    if (
        not job.source_preserved
        or job.future_layout_requested
        or job.story_arc_import_requested
        or job.story_arc_materialization_requested
        or job.removed_library_root_snapshot
        or file.library_file_id
        or details.get("safety_exception")
        or details.get("library_adoption")
        or details.get("nested_repair")
        or (isinstance(metadata, dict) and metadata.get("nested_comic"))
        or await session.scalar(
            select(ImportedStoryArcEntry.id)
            .where(ImportedStoryArcEntry.import_file_id == file.id)
            .limit(1)
        )
    ):
        raise review.conflict()
    roots = await execution.execution_roots(session, job, lock=lock)
    path = Path(file.file_path)
    formats = await resolve_import_file_extensions(session, job.file_formats)
    if path.suffix.lower() not in formats or path.name != file.file_name:
        raise review.conflict()
    if await session.scalar(
        select(LibraryFile.id)
        .where(
            LibraryFile.file_path.in_(
                [file.file_path, str(file.source_signature.get("resolved_path"))]
            )
        )
        .limit(1)
    ):
        raise review.conflict()
    normalize = job.convert_to_preferred_format or job.update_embedded_comicinfo_from_match
    if job.file_handling_mode == ImportFileHandlingMode.IN_PLACE:
        if job.move_to_library or job.effective_transfer_method != "leave_in_place" or normalize:
            raise review.conflict()
        root, _, _ = await resolve_referenced_library_root(session, path, None)
    else:
        if (
            not job.move_to_library
            or job.effective_transfer_method != "copy"
            or not job.target_library_root_id
        ):
            raise review.conflict()
        managed = await session.get(LibraryRoot, job.target_library_root_id)
        if not managed:
            raise review.conflict()
        root = managed
    proof, conversion = await asyncio.to_thread(
        _verify_source,
        Path(job.source_path),
        path,
        Path(root.path),
        dict(file.source_signature or {}),
        file.file_size,
        job.file_handling_mode == ImportFileHandlingMode.MANAGED_COPY,
        normalize,
        await is_dangerous_file_blocking_enabled(session),
        await get_archive_size_limit_bytes(session),
    )
    return root.id, review.revision(roots, review.row_digest(root), proof), conversion


async def _review(
    session: AsyncSession,
    job_id: int,
    file_id: int,
    key: ApiPrincipal,
    confirmation: str | None,
) -> tuple[RecoveryPreview, dict[str, Any]]:
    lock = confirmation is not None
    job = await review.review_job(session, job_id, lock=lock)
    file = await session.get(ImportedFile, file_id, with_for_update=lock)
    if not file or file.import_job_id != job.id:
        raise NotFoundError("Import file", file_id)
    group = await follow_up.require_group(session, job, file.import_series_id, lock=lock)
    if (
        not file.matched_issue_id
        or not native_review_source(job, group)
        or not native_recovery_row(group)
    ):
        raise review.conflict()
    # The worker accepts a whole group. Also exclude safety holds and failed
    # files that don't count as pending issue choices in the readiness report.
    siblings = select(ImportedFile.import_job_id, ImportedFile.status).where(
        ImportedFile.import_series_id == group.id, ImportedFile.id != file.id
    )
    rows = await session.execute(siblings.with_for_update() if lock else siblings)
    settled = {
        ImportedFileStatus.IMPORTED,
        ImportedFileStatus.SKIPPED,
        ImportedFileStatus.ALREADY_OWNED,
        ImportedFileStatus.DUPLICATE_FILE,
    }
    if any(owner != job.id or status not in settled for owner, status in rows):
        raise PullboxError(
            "Resolve the other files in this group in Import Follow-up first.",
            "IMPORT_GROUP_REVIEW_REQUIRED",
            409,
        )
    ready = await readiness.check(session, job.id, file.id)
    if not ready.ready_for_review:
        raise PullboxError(ready.message, "IMPORT_RECOVERY_BLOCKED", 409)
    if ready.other_files_to_review:
        raise review.conflict()
    record = (await workspace.file_records(session, job, [file], [group]))[0]
    decision = ImportReview(
        job_id=job.id,
        action="match_file",
        file=record,
        selected=False,
        series=(await workspace.series_records(session, job, [group]))[0],
        affected_files=1,
        effect="Recover the staged issue.",
        confirmation="",
    )
    scope = await matches.prepare_issue(
        session, job, file.matched_issue_id, decision, key.user_id, lock=lock, follow_up=True
    )
    if not decision.target_issue or not decision.target_series:
        raise review.conflict()
    issue = await session.get(Issue, decision.target_issue.id)
    series = await session.get(Series, decision.target_series.id)
    if not issue or not series:
        raise review.conflict()
    # The approval covers the values going into the copy, not just its public summary.
    payload = (
        await build_comicinfo_payload_for_issue(session, issue)
        if job.update_embedded_comicinfo_from_match
        else None
    )
    root_id, proof, conversion = await _effects(session, job, file, lock=lock)
    plan = RecoveryPreview(
        job_id=job.id,
        file=record,
        target_series=decision.target_series,
        target_issue=decision.target_issue,
        handling=job.file_handling_mode,
        target_library_root_id=root_id,
        conversion=conversion,
        xml=job.update_embedded_comicinfo_from_match,
        confirmation="",
    )
    review.bind_review(
        key,
        plan,
        [
            review.row_digest(job),
            review.row_digest(group),
            review.row_digest(file),
            review.revision(
                series.path, series.library_root_id, series.updated_at, issue.updated_at, payload
            ),
            review.revision(scope, decision.target_editions),
            proof,
        ],
        confirmation,
        salt="api-v2-import-follow-up-recovery",
    )
    return plan, scope


async def preview(
    session: AsyncSession, job_id: int, file_id: int, key: ApiPrincipal
) -> RecoveryPreview:
    plan, _ = await _review(session, job_id, file_id, key, None)
    return plan


async def confirm(
    session: AsyncSession, job_id: int, file_id: int, key: ApiPrincipal, body: ConfirmRecovery
) -> None:
    plan, scope = await _review(session, job_id, file_id, key, body.confirmation)
    if body.file_id != file_id or body.library_issue_id != plan.target_issue.id:
        raise review.conflict()
    if (body.confirm_conversion, body.confirm_xml) != (plan.conversion, plan.xml):
        raise PullboxError(
            "Approve only the effects listed in the preview.", "IMPORT_APPROVAL_REQUIRED", 422
        )
    decision = OrphanRecoveryDecision(
        imported_file_id=file_id,
        action="assign",
        library_issue_id=body.library_issue_id,
        review_token=await sign_review_scope(session, scope),
    )
    # Recovery is limited to an existing series. Don't attach a provider client
    # that could fetch different Comic Vine values while rendering the XML.
    service = build_import_control_service()
    await service.recover_orphan(
        session,
        plan.file.series_id,
        RecoverOrphanRequest(decisions=[decision]),
        actor_id=key.user_id,
    )
