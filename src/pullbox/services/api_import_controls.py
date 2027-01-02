"""Reviewed controls for the exact scan or execution approved by a v2 key."""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.composition.services import build_import_control_service
from pullbox.core.api_keys import ApiScope
from pullbox.core.config_resolver import get_application_secret
from pullbox.core.exceptions import NotFoundError, PullboxError
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportJob,
    ImportJobAction,
    ImportJobActionStatus,
    ImportJobLog,
    ImportJobStatus,
    ImportSeriesStatus,
    ImportSourceType,
)
from pullbox.models.series import Series
from pullbox.schemas.api_imports import ImportControlPreview, ImportRecord
from pullbox.schemas.api_metadata import ControlAction, ControlApproval, MetadataControl
from pullbox.services import api_imports as workspace
from pullbox.services.api_import_execution import (
    check_sources,
    execution_effects,
    execution_roots,
    file_approval,
    library_targets,
)
from pullbox.services.api_import_review import conflict, review_job, revision, row_digest
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.import_file_selection import not_excluded_from_review
from pullbox.services.import_scan_selection import STAMP, verify_scan_selection
from pullbox.services.import_workflow_state import sync_progress_snapshot_state

_EFFECTS: dict[ControlAction, str] = {
    "pause": "Pause the approved import at a safe checkpoint. Keep completed work.",
    "resume": "Continue the original file and metadata approvals from the saved checkpoint.",
    "cancel": "Cancel before execution. Keep source files, selections and import history.",
}


_SCAN_PHASES = {
    "inventory": ImportJobStatus.SCANNING,
    "scanning": ImportJobStatus.SCANNING,
    "analyzing": ImportJobStatus.ANALYZING,
    "matching": ImportJobStatus.MATCHING,
    "file_matching": ImportJobStatus.FILE_MATCHING,
}


@dataclass(frozen=True)
class _Approval:
    stamp: dict[str, Any]
    scan: bool


def scan_owner(job: ImportJob, key: ApiPrincipal) -> str:
    return revision("scan", job.id, job.created_at, key.user_id, key.key_id)


def _approval(job: ImportJob, key: ApiPrincipal) -> _Approval | None:
    policy = job.ingest_policy_snapshot or {}
    # Execution supersedes scan ownership, even if another key approved it.
    scan = "api_v2_execution" not in policy
    stamp = policy.get(STAMP if scan else "api_v2_execution")
    if not isinstance(stamp, dict):
        return None
    owner = (
        scan_owner(job, key) if scan else revision(job.id, job.created_at, key.user_id, key.key_id)
    )
    if stamp.get("owner") != owner:
        return None
    return _Approval(stamp, scan)


def _permitted(approval: _Approval, key: ApiPrincipal) -> bool:
    required = {ApiScope.READ, ApiScope.LIBRARY, ApiScope.METADATA}
    if not approval.scan and approval.stamp.get("acquisition") is not False:
        required.add(ApiScope.ACQUISITION)
    return required.issubset(key.scopes)


def _scan_controls(job: ImportJob) -> list[ControlAction]:
    state = job.progress_snapshot or {}
    phase = _SCAN_PHASES.get(state.get("phase", ""))
    if (
        state.get("mode") != "scan"
        or phase is None
        or job.source_type != ImportSourceType.FILESYSTEM
        or not job.scan_started_at
        or job.import_started_at
        or job.total_files_imported
        or job.series_imported
        or job.monitored
        or job.search_on_add
    ):
        return []
    if job.status == phase:
        return ["pause"]
    if job.status in (ImportJobStatus.PAUSED, ImportJobStatus.STALLED):
        return ["resume"]
    return []


async def _controls(
    session: AsyncSession, job: ImportJob, approval: _Approval
) -> list[ControlAction]:
    snapshot = job.progress_snapshot or {}
    if (
        not workspace.idle(job)
        or job.import_completed_at
        or job.story_arc_placement_followup_pending
        or job.story_arc_import_requested
        or job.story_arc_materialization_requested
        or job.future_layout_requested
        or job.removed_library_root_snapshot
        or snapshot.get("phase") in {"rollback", "story_arc_placements"}
        or snapshot.get("pause_reason") in {"restored_backup", "startup_recovery"}
        or snapshot.get("deferred_recovery")
        or snapshot.get("clean_library_adoption")
    ):
        return []
    if approval.scan:
        return _scan_controls(job)
    if snapshot.get("mode") != "import" or approval.stamp.get("effects") != execution_effects(job):
        return []
    if job.status == ImportJobStatus.IMPORTING:
        return ["pause"]
    if job.status not in (ImportJobStatus.PAUSED, ImportJobStatus.STALLED):
        return []
    if job.import_started_at:
        return ["resume"]
    # A missing timestamp alone does not prove that no work was performed.
    if (
        job.series_imported
        or job.series_failed
        or job.total_files_imported
        or job.total_files_failed
        or await session.scalar(
            select(ImportJobAction.id).where(ImportJobAction.import_job_id == job.id).limit(1)
        )
        or await session.scalar(
            select(ImportJobLog.id)
            .where(
                ImportJobLog.import_job_id == job.id,
                ImportJobLog.event == "import_execution_started",
            )
            .limit(1)
        )
        or await session.scalar(
            select(ImportedFile.id)
            .where(
                ImportedFile.import_job_id == job.id,
                (ImportedFile.library_file_id.is_not(None))
                | (ImportedFile.status == ImportedFileStatus.IMPORTED),
            )
            .limit(1)
        )
    ):
        return []
    if job.status == ImportJobStatus.PAUSED and snapshot.get("phase") == "queued":
        return ["resume", "cancel"]
    return ["resume"]


async def records(
    session: AsyncSession, jobs: Sequence[ImportJob], key: ApiPrincipal
) -> list[ImportRecord]:
    summaries = await workspace.job_records(session, jobs)
    for job, summary in zip(jobs, summaries, strict=True):
        approval = _approval(job, key)
        if approval and _permitted(approval, key):
            summary.controls = await _controls(session, job, approval)
    return summaries


async def _pending_series(
    session: AsyncSession, job: ImportJob, groups: set[int], *, lock: bool
) -> set[int]:
    query = select(ImportedSeries).where(
        ImportedSeries.import_job_id == job.id,
        ImportedSeries.status.in_([ImportSeriesStatus.CONFIRMED, ImportSeriesStatus.IMPORTING]),
    )
    pending = set()
    created = {}
    for group in await session.scalars(query.with_for_update() if lock else query):
        cv_id = group.user_selected_cv_id or group.cv_id
        if group.id not in groups or not cv_id:
            raise conflict()
        if group.series_id is None:
            pending.add(cv_id)
        else:
            created[group.series_id] = (group.id, cv_id)
    if created:
        # A partially processed group may already have created its series. Never
        # adopt a series added by another operation while this import was paused.
        actions = select(ImportJobAction.payload).where(
            ImportJobAction.import_job_id == job.id,
            ImportJobAction.action_type == "series_created",
            ImportJobAction.status == ImportJobActionStatus.COMPLETED,
            ImportJobAction.rolled_back_at.is_(None),
        )
        owned = {
            (p.get("series_id"), p.get("import_series_id")) for p in await session.scalars(actions)
        }
        series = select(Series.id, Series.comicvine_id).where(Series.id.in_(created))
        current = dict(
            (await session.execute(series.with_for_update() if lock else series)).tuples().all()
        )
        for series_id, (group_id, cv_id) in created.items():
            if (series_id, group_id) not in owned or current.get(series_id) != cv_id:
                raise conflict()
    return pending


async def _resume_evidence(
    session: AsyncSession, job: ImportJob, stamp: dict[str, Any], *, lock: bool
) -> str:
    if stamp.get("roots") != await execution_roots(session, job, lock=lock):
        raise conflict()
    # A resumed import can only narrow the approved work as files complete.
    groups = set(stamp.get("series_ids", []))
    files = stamp.get("files")
    if not isinstance(files, dict) or not files:
        raise conflict()
    pending = await _pending_series(session, job, groups, lock=lock)
    targets: dict[int, tuple[int, int | None]] = {}
    query = (
        select(ImportedFile, ImportedSeries)
        .join(ImportedSeries, ImportedFile.import_series_id == ImportedSeries.id)
        .where(
            ImportedSeries.import_job_id == job.id,
            ImportedSeries.status.in_([ImportSeriesStatus.CONFIRMED, ImportSeriesStatus.IMPORTING])
            | (
                (ImportedSeries.status == ImportSeriesStatus.DUPLICATE)
                & ImportedFile.include_in_import.is_(True)
            ),
            ImportedFile.status.in_([ImportedFileStatus.MATCHED, ImportedFileStatus.CONFIRMED]),
            not_excluded_from_review(),
        )
        .order_by(ImportedFile.id)
    )
    rows = await session.stream(
        query.with_for_update() if lock else query, execution_options={"yield_per": 100}
    )
    remaining: list[str] = []
    sources = []
    try:
        async for file, group in rows:
            if (
                group.id not in groups
                or file.import_job_id != job.id
                or file.library_file_id
                or file.conflict_group_id
                or files.get(str(file.id)) != file_approval(file, group)
            ):
                raise conflict()
            if group.status == ImportSeriesStatus.DUPLICATE:
                if (
                    not file.matched_issue_id
                    or not group.series_id
                    or file.matched_issue_id in targets
                ):
                    raise conflict()
                targets[file.matched_issue_id] = (group.series_id, file.matched_issue_cv_id)
            remaining.append(revision(row_digest(file), row_digest(group)))
            sources.append((file.file_path, dict(file.source_signature)))
    finally:
        await rows.close()
    if not job.import_started_at and len(remaining) != len(files):
        raise conflict()
    library = await library_targets(session, pending, targets, lock=lock)
    await asyncio.to_thread(check_sources, sources)
    return revision(remaining, library)


async def review(
    session: AsyncSession, job_id: int, key: ApiPrincipal, request: MetadataControl
) -> tuple[ImportJob, ImportControlPreview]:
    confirming = isinstance(request, ControlApproval)
    job = await review_job(session, job_id, lock=confirming)
    approval = _approval(job, key)
    if not approval:
        raise NotFoundError("Import", job_id)
    if not _permitted(approval, key):
        raise PullboxError("This import requires acquisition:write.", "INSUFFICIENT_SCOPE", 403)
    summary = (await records(session, [job], key))[0]
    if request.action not in summary.controls:
        raise conflict()
    remaining = None
    effect = _EFFECTS[request.action]
    if approval.scan:
        effect = "Pause the scan at a safe checkpoint. Keep the selected files and history."
        if request.action == "resume":
            await verify_scan_selection(
                session,
                job,
                staged=_SCAN_PHASES[job.progress_snapshot["phase"]] != ImportJobStatus.SCANNING,
                lock=confirming,
            )
            effect = (
                "Resume the selected scan. Matching may contact metadata providers again. "
                "Stop at Review without importing files."
            )
    elif request.action == "resume":
        remaining = await _resume_evidence(session, job, approval.stamp, lock=confirming)
        if approval.stamp["acquisition"]:
            effect += " This can enable monitoring or start searches."
    digest = revision(request.action, row_digest(job), summary.model_dump(mode="json"), remaining)
    signer = URLSafeTimedSerializer(get_application_secret(), salt="api-v2-import-control")
    if isinstance(request, ControlApproval):
        try:
            if signer.loads(request.confirmation, max_age=600) != digest:
                raise conflict()
        except BadData as exc:
            raise conflict() from exc
    return job, ImportControlPreview(
        job=summary, action=request.action, effect=effect, confirmation=signer.dumps(digest)
    )


async def apply(
    session: AsyncSession, job_id: int, key: ApiPrincipal, request: ControlApproval
) -> ImportJob:
    job, preview = await review(session, job_id, key, request)
    service = build_import_control_service()
    if request.action == "pause":
        return await service.pause_job(session, job_id)
    if request.action == "resume":
        expected = ImportJobStatus.IMPORTING
        if preview.job.mode == "scan":
            expected = _SCAN_PHASES[job.progress_snapshot["phase"]]
        resumed = await service.resume_job(session, job_id)
        if resumed.status != expected:
            raise conflict()
        return resumed

    # The browser's request_cancel deletes or rolls back; neither is an API stop.
    job.status = ImportJobStatus.CANCELLED
    job.error_message = None
    message = "Cancelled before execution. Source files and history retained."
    sync_progress_snapshot_state(job, mode="import", phase="done", progress=100, message=message)
    session.add(
        ImportJobLog(import_job_id=job.id, level="INFO", event="import_cancelled", message=message)
    )
    await session.flush()
    return job
