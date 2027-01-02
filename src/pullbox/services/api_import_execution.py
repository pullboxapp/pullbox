"""Bind a reviewed collection import to its saved selection and effective policy."""

import asyncio
import hashlib
from pathlib import Path

from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.composition.services import build_import_control_service
from pullbox.core.api_keys import ApiScope
from pullbox.core.config_resolver import get_application_secret
from pullbox.core.exceptions import PullboxError
from pullbox.core.library_file_ownership import (
    build_file_identity_signature,
    validate_file_identity_signature,
)
from pullbox.models.import_job import ImportedFile as File
from pullbox.models.import_job import ImportedFileStatus as FileStatus
from pullbox.models.import_job import ImportedSeries as Group
from pullbox.models.import_job import ImportFileHandlingMode, ImportJob, ImportJobStatus
from pullbox.models.import_job import ImportSeriesStatus as Status
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile, LibraryRoot
from pullbox.models.series import Series
from pullbox.models.story_arc import ImportedStoryArcStatus
from pullbox.models.story_arc_import import ImportedStoryArc as Arc
from pullbox.schemas.api_imports import ConfirmExecution, ImportExecution
from pullbox.schemas.import_job import ConfirmImportRequest
from pullbox.services import api_imports as workspace
from pullbox.services.api_import_review import conflict, review_job, revision, row_digest
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.import_confirm_policy import apply_confirm_import_policy
from pullbox.services.import_file_selection import not_excluded_from_review
from pullbox.services.import_workflow_state import ACTIVE_IMPORT_JOB_STATUSES


def check_sources(sources: list[tuple[str, dict[str, object]]]) -> None:
    for path, expected in sources:
        validate_file_identity_signature(expected, build_file_identity_signature(Path(path)))


async def _policy(session: AsyncSession, job: ImportJob) -> ImportJob:
    # Run the same policy as confirmation, but never dirty the staged job during preview.
    snapshot = ImportJob(
        id=job.id,
        source_type=job.source_type,
        file_handling_mode=job.file_handling_mode,
        target_library_root_id=job.target_library_root_id,
        monitored=job.monitored,
    )
    await apply_confirm_import_policy(session, snapshot, ConfirmImportRequest(series_ids=[]))
    return snapshot


def execution_effects(job: ImportJob) -> str:
    snapshot = dict(job.ingest_policy_snapshot or {})
    snapshot.pop("api_v2_execution", None)
    return revision(
        job.target_library_root_id,
        job.file_handling_mode,
        snapshot,
        job.effective_transfer_method,
        job.source_preserved,
        job.move_to_library,
        job.convert_to_preferred_format,
        job.update_embedded_comicinfo_from_match,
        job.monitored,
        job.search_on_add,
    )


async def _check_job(session: AsyncSession, job: ImportJob, *, lock: bool) -> list[str]:
    if (
        not workspace.editable(job)
        or job.future_layout_requested
        or job.story_arc_import_requested
        or job.story_arc_materialization_requested
        or job.story_arc_placement_followup_pending
        or job.removed_library_root_snapshot
        or job.import_started_at
        or job.import_completed_at
    ):
        raise conflict()
    if await session.scalar(
        select(ImportJob.id)
        .where(ImportJob.id != job.id, ImportJob.status.in_(ACTIVE_IMPORT_JOB_STATUSES))
        .limit(1)
    ):
        raise conflict()
    arcs = select(Arc).where(Arc.import_job_id == job.id).order_by(Arc.id)
    for arc in await session.scalars(arcs.with_for_update() if lock else arcs):
        if arc.selected_for_import or arc.status == ImportedStoryArcStatus.CONFIRMED:
            raise conflict()
    return await execution_roots(session, job, lock=lock)


async def execution_roots(session: AsyncSession, job: ImportJob, *, lock: bool) -> list[str]:
    roots = select(LibraryRoot).order_by(LibraryRoot.id)
    if job.file_handling_mode == ImportFileHandlingMode.MANAGED_COPY:
        roots = roots.where(
            LibraryRoot.id == job.target_library_root_id,
            LibraryRoot.enabled.is_(True),
            LibraryRoot.allow_managed_writes.is_(True),
        )
    else:
        roots = roots.where(
            LibraryRoot.enabled.is_(True), LibraryRoot.allow_referenced_registrations.is_(True)
        )
    evidence = [
        revision(
            root.id,
            root.path,
            root.enabled,
            root.allow_managed_writes,
            root.allow_referenced_registrations,
        )
        for root in await session.scalars(roots.with_for_update() if lock else roots)
    ]
    if not evidence:
        raise conflict()
    return evidence


def _eligible(file: File, group: Group) -> bool:
    diagnostics = file.diagnostics or {}
    action = diagnostics.get("review_source_action")
    if file.status == FileStatus.CONFIRMED or (
        isinstance(action, dict) and action.get("state") in {"pending", "matching"}
    ):
        raise conflict()
    if group.status == Status.DUPLICATE:
        if not file.include_in_import:
            return False
        if not group.series_id or not file.matched_issue_id:
            raise conflict()
    elif (
        not group.selected_for_import
        or file.status != FileStatus.MATCHED
        or not workspace.chosen(file, group)
    ):
        return False
    elif file.matched_issue_id or group.series_id:
        raise conflict()
    metadata = diagnostics.get("source_metadata")
    if (
        not workspace.selectable(file, group)
        or file.library_file_id
        or file.conflict_group_id
        or (
            not file.matched_issue_id
            and not file.matched_issue_cv_id
            and file.parsed_issue_number is None
        )
        or not file.source_signature
        or diagnostics.get("review_selection") is False
        or diagnostics.get("safety_exception")
        or diagnostics.get("library_adoption")
        or diagnostics.get("nested_repair")
        or (isinstance(metadata, dict) and metadata.get("nested_comic"))
    ):
        raise conflict()
    return True


async def library_targets(
    session: AsyncSession,
    new_series: set[int],
    targets: dict[int, tuple[int, int | None]],
    *,
    lock: bool,
) -> str:
    # A new-series approval must never become a merge into a series added since review.
    if new_series and await session.scalar(
        select(Series.id).where(Series.comicvine_id.in_(new_series)).limit(1)
    ):
        raise conflict()
    if not targets:
        return ""
    owned = (
        select(LibraryFile.id)
        .where((LibraryFile.issue_id == Issue.id) | (LibraryFile.copy_issue_id == Issue.id))
        .exists()
    )
    query = (
        select(
            Issue.id,
            Issue.series_id,
            Issue.comicvine_id,
            Issue.status,
            Issue.issue_number,
            Issue.issue_number_text,
            Series.comicvine_id,
            Series.path,
            Series.library_root_id,
            Series.monitored,
        )
        .join(Series, Issue.series_id == Series.id)
        .where(
            Issue.id.in_(targets),
            ~owned,
            Issue.status.not_in([IssueStatus.OWNED, IssueStatus.DOWNLOADING]),
        )
        .order_by(Issue.id)
    )
    rows = (await session.execute(query.with_for_update() if lock else query)).all()
    if len(rows) != len(targets):
        raise conflict()
    for row in rows:
        parent_id, cv_id = targets[row.id]
        if row.series_id != parent_id or (cv_id and cv_id != row.comicvine_id):
            raise conflict()
    return revision([tuple(row) for row in rows])


def file_approval(file: File, group: Group) -> str:
    # Group status and counters advance while importing, but never authorize a
    # new source, a different match or a new safety exception on resume.
    return revision(
        file.id,
        file.file_path,
        file.file_size,
        file.source_signature,
        file.matched_issue_id,
        file.matched_issue_cv_id,
        file.parsed_issue_number,
        file.diagnostics,
        group.id,
        group.cv_id,
        group.user_selected_cv_id,
        group.series_id if group.status == Status.DUPLICATE else None,
    )


async def _selection(
    session: AsyncSession, job: ImportJob, plan: ImportExecution, *, lock: bool
) -> tuple[str, dict[str, str]]:
    groups = select(Group).where(Group.import_job_id == job.id).order_by(Group.id)
    parents = {g.id: g for g in await session.scalars(groups.with_for_update() if lock else groups)}
    proof = hashlib.sha256()
    required = set()
    new_series = set()
    targets: dict[int, tuple[int, int | None]] = {}
    for group in parents.values():
        if group.status in (Status.CONFIRMED, Status.IMPORTING):
            raise conflict()
        if group.selected_for_import and group.status != Status.DUPLICATE:
            cv_id = group.user_selected_cv_id or group.cv_id
            if group.status != Status.MATCHED or not cv_id:
                raise conflict()
            required.add(group.id)
            new_series.add(cv_id)
        proof.update(row_digest(group).encode())
    files = select(File).where(File.import_job_id == job.id).order_by(File.id)
    if lock:
        files = files.with_for_update()
    sources = []
    approvals = {}
    selected = set()
    rows = await session.stream_scalars(files.execution_options(yield_per=100))
    try:
        async for file in rows:
            parent = parents.get(file.import_series_id)
            if not parent:
                raise conflict()
            proof.update(row_digest(file).encode())
            if not _eligible(file, parent):
                continue
            if len(plan.file_ids) >= 10000:
                raise conflict()
            if file.matched_issue_id and parent.series_id:
                if file.matched_issue_id in targets:
                    raise conflict()
                targets[file.matched_issue_id] = (parent.series_id, file.matched_issue_cv_id)
            plan.file_ids.append(file.id)
            if lock:
                approvals[str(file.id)] = file_approval(file, parent)
            plan.source_bytes += file.file_size
            selected.add(parent.id)
            sources.append((file.file_path, dict(file.source_signature)))
    finally:
        await rows.close()
    if not sources or not required.issubset(selected):
        raise conflict()
    plan.series_ids = sorted(selected)
    library = await library_targets(session, new_series, targets, lock=lock)
    await asyncio.to_thread(check_sources, sources)
    return revision(proof.hexdigest(), library), approvals


async def review_execution(
    session: AsyncSession, job_id: int, key: ApiPrincipal, request: ConfirmExecution | None = None
) -> ImportExecution:
    lock = request is not None
    job = await review_job(session, job_id, lock=lock)
    roots = await _check_job(session, job, lock=lock)
    policy = await _policy(session, job)
    acquire = bool(policy.monitored or policy.search_on_add)
    if acquire and ApiScope.ACQUISITION not in key.scopes:
        raise PullboxError("This import requires acquisition:write.", "INSUFFICIENT_SCOPE", 403)
    plan = ImportExecution(
        job_id=job.id,
        handling=policy.file_handling_mode,
        target_library_root_id=policy.target_library_root_id,
        source_preserved=policy.source_preserved,
        series_ids=[],
        file_ids=[],
        source_bytes=0,
        # The embedded writer also normalizes non-CBZ sources before writing.
        conversion=policy.convert_to_preferred_format
        or policy.update_embedded_comicinfo_from_match,
        xml=policy.update_embedded_comicinfo_from_match,
        search_on_add=policy.search_on_add,
        requires_acquisition_confirmation=acquire,
        confirmation="",
    )
    files, approvals = await _selection(session, job, plan, lock=lock)
    signature = revision(
        key.user_id,
        key.key_id,
        row_digest(job),
        roots,
        files,
        execution_effects(policy),
        plan.model_dump(mode="json"),
    )
    signer = URLSafeTimedSerializer(get_application_secret(), salt="api-v2-import-execution")
    if request is None:
        plan.confirmation = signer.dumps(signature)
        return plan
    try:
        if (
            signer.loads(request.confirmation, max_age=600) != signature
            or sorted(request.file_ids) != plan.file_ids
        ):
            raise conflict()
    except BadData as exc:
        raise conflict() from exc
    if (request.confirm_conversion, request.confirm_xml, request.confirm_acquisition) != (
        plan.conversion,
        plan.xml,
        acquire,
    ):
        raise PullboxError(
            "Approve only the effects listed in the preview.", "IMPORT_APPROVAL_REQUIRED", 422
        )
    await _confirm_exact(session, policy, plan)
    # Confirmation replaces this private policy snapshot, unlike progress or log records.
    job.ingest_policy_snapshot = {
        **job.ingest_policy_snapshot,
        "api_v2_execution": {
            "owner": revision(job.id, job.created_at, key.user_id, key.key_id),
            "effects": execution_effects(job),
            "acquisition": acquire,
            "files": approvals,
            "series_ids": plan.series_ids,
            "roots": roots,
        },
    }
    await session.flush()
    await session.refresh(job, ["updated_at"])
    return plan


async def _confirm_exact(session: AsyncSession, policy: ImportJob, plan: ImportExecution) -> None:
    confirmed = await build_import_control_service().confirm_import(
        session, plan.job_id, ConfirmImportRequest(series_ids=[])
    )
    # The shared service can re-read settings or reject individual targets. Never queue a subset.
    actual = await session.scalars(
        select(File.id)
        .join(Group, File.import_series_id == Group.id)
        .where(
            Group.import_job_id == plan.job_id,
            (Group.status == Status.CONFIRMED)
            | ((Group.status == Status.DUPLICATE) & File.include_in_import.is_(True)),
            File.status.in_([FileStatus.MATCHED, FileStatus.CONFIRMED]),
            not_excluded_from_review(),
        )
        .order_by(File.id)
    )
    if (
        confirmed.status != ImportJobStatus.IMPORTING
        or execution_effects(confirmed) != execution_effects(policy)
        or list(actual) != plan.file_ids
    ):
        raise conflict()
