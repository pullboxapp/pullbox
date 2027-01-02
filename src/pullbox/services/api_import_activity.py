"""Read-only projections of durable import checkpoints, events and file outcomes."""

from collections import Counter
from collections.abc import Sequence

from sqlalchemy import String, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError
from pullbox.models.import_job import (
    ImportedFile,
    ImportedSeries,
    ImportJob,
    ImportJobAction,
    ImportJobLog,
    ImportJobStatus,
)
from pullbox.schemas.api_imports import (
    FileOutcome,
    ImportActivity,
    ImportEvent,
    JobActivity,
    RegistrationOutcome,
)
from pullbox.services import api_import_controls as controls
from pullbox.services import api_imports as workspace
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.import_event_logging import IMPORT_ROOT_SUMMARY_EVENTS
from pullbox.services.import_history_scope import FOLLOW_UP_FILE_STATUSES, pending_issue_choice
from pullbox.services.import_workflow_state import ACTIVE_IMPORT_JOB_STATUSES

LEVELS = ("debug", "info", "warning", "error")
_PHASES = frozenset(
    {
        "analyzing",
        "clean_library_preparing",
        "deferred_recovery",
        "done",
        "file_matching",
        "import",
        "importing",
        "inventory",
        "matching",
        "metadata_sync",
        "queued",
        "review",
        "rollback",
        "rollback_preserved",
        "scanning",
        "source_verification",
        "story_arc_placements",
        "story_arcs",
    }
)
# The event column is free text, including in older backups. Unknown names must
# not become public just because they look like a worker event.
_EVENTS = IMPORT_ROOT_SUMMARY_EVENTS | {
    "import_paused",
    "import_cancelled",
    "import_failed",
    "import_retry_created",
    "import_file_dismissed",
    "import_library_series_matched",
    "import_follow_up_series_matched",
    "import_follow_up_issue_matched",
    "import_library_issue_matched",
    "import_orphan_dismissed",
    "import_matching_completed",
    "import_file_matching_completed",
    "import_matching_provider_degraded",
    "import_file_matching_provider_degraded",
    "import_file_matching_deferred_provider_error",
    "import_series_added",
    "import_series_failed",
    "import_series_no_eligible_files",
    "import_duplicate_series_merge_started",
    "import_duplicate_series_merge_failed",
    "import_file_metadata_conflict",
    "import_file_metadata_needs_review",
    "import_file_comicinfo_enrichment_deferred",
    "import_file_comicinfo_updated",
    "import_archive_metadata_retry_requested",
    "import_archive_publication_recovered",
    "import_archive_publication_recovery_deferred",
    "import_comicinfo_enrichment_failed",
    "import_file_failed",
    "import_file_placed",
    "import_file_place_failed",
    "import_file_skipped_existing",
    "import_file_converted_to_cbz",
    "import_file_safety_blocked",
    "import_file_source_revalidation_failed",
    "import_file_destination_review_required",
    "import_file_normalization_skipped_for_safety",
    "import_rollback_action_started",
    "import_rollback_action_completed",
    "import_rollback_action_failed",
    "import_rollback_action_retry_completed",
    "import_story_arc_staging_completed",
    "import_story_arc_resolution_completed",
    "import_story_arc_identity_review_required",
    "import_dedup_completed",
    "import_pause_recovered_on_startup",
    "import_job_recovered_on_startup",
    "import_cancel_recovered_on_startup",
    "managed_copy_preflight_blocked",
}


def _code(value: object, allowed: frozenset[str]) -> str | None:
    return value if isinstance(value, str) and value in allowed else None


def _number(value: object, *, minimum: int = 0, maximum: int = 2**31 - 1) -> int | None:
    return value if type(value) is int and minimum <= value <= maximum else None


def _level(raw: str) -> str:
    level = raw.lower()
    return level if level in LEVELS else "other"


async def active(session: AsyncSession, key: ApiPrincipal) -> ImportActivity:
    # Review is part of Collection but no longer occupies the worker.
    row = (
        await session.execute(
            select(ImportJob, func.count().over())
            .where(
                ImportJob.archived_at.is_(None),
                ImportJob.status.in_(ACTIVE_IMPORT_JOB_STATUSES - {ImportJobStatus.REVIEW}),
            )
            .order_by(ImportJob.created_at, ImportJob.id)
            .limit(1)
        )
    ).first()
    if row:
        job, count = row
        return ImportActivity(
            state="active",
            job=(await controls.records(session, [job], key))[0],
            queued_count=count - 1,
        )
    failed = await session.scalar(
        select(ImportJob)
        .where(ImportJob.archived_at.is_(None), ImportJob.status == ImportJobStatus.FAILED)
        .order_by(ImportJob.created_at.desc(), ImportJob.id.desc())
        .limit(1)
    )
    if failed:
        return ImportActivity(
            state="failed", job=(await controls.records(session, [failed], key))[0]
        )
    return ImportActivity(state="idle", job=None)


type Reference = tuple[int | None, int | None]


async def _references(
    session: AsyncSession, job_id: int, candidates: list[Reference]
) -> list[Reference]:
    # Validate identifiers in batches against this job. Do not guess by filename,
    # path or a library ID that may since have been reassigned.
    file_ids = {f for _, f in candidates if f is not None}
    parents = (
        dict(
            (
                await session.execute(
                    select(ImportedFile.id, ImportedFile.import_series_id).where(
                        ImportedFile.import_job_id == job_id, ImportedFile.id.in_(file_ids)
                    )
                )
            )
            .tuples()
            .all()
        )
        if file_ids
        else {}
    )
    group_ids = {g for g, _ in candidates if g is not None} | set(parents.values())
    valid = (
        set(
            await session.scalars(
                select(ImportedSeries.id).where(
                    ImportedSeries.import_job_id == job_id, ImportedSeries.id.in_(group_ids)
                )
            )
        )
        if group_ids
        else set()
    )
    result: list[Reference] = []
    for group, file in candidates:
        if file is not None:
            parent = parents.get(file)
            if parent is None or (group is not None and group != parent):
                result.append((None, None))
                continue
            group = parent
        result.append((group, file) if group in valid else (None, None))
    return result


async def checkpoint(session: AsyncSession, job: ImportJob, key: ApiPrincipal) -> JobActivity:
    snapshot = job.progress_snapshot or {}
    groups = await session.execute(
        select(ImportJobLog.level, func.count())
        .where(ImportJobLog.import_job_id == job.id)
        .group_by(ImportJobLog.level)
    )
    counts: Counter[str] = Counter()
    for raw, count in groups:
        counts[_level(raw)] += count
    series, file = (
        await _references(
            session,
            job.id,
            [
                (
                    _number(snapshot.get("current_series_id"), minimum=1),
                    _number(snapshot.get("current_file_id"), minimum=1),
                )
            ],
        )
    )[0]
    return JobActivity(
        job=(await controls.records(session, [job], key))[0],
        phase=_code(snapshot.get("phase"), _PHASES),
        series_id=series,
        file_id=file,
        file_progress=_number(snapshot.get("current_file_progress_pct"), maximum=100)
        if file
        else None,
        elapsed_seconds=_number(snapshot.get("elapsed_seconds")),
        estimated_seconds_remaining=_number(snapshot.get("estimated_seconds_remaining")),
        scan_started_at=job.scan_started_at,
        scan_completed_at=job.scan_completed_at,
        match_started_at=job.match_started_at,
        match_completed_at=job.match_completed_at,
        import_started_at=job.import_started_at,
        import_completed_at=job.import_completed_at,
        event_counts=dict(counts),
    )


async def _event_references(
    session: AsyncSession, job_id: int, rows: Sequence[ImportJobLog]
) -> list[Reference]:
    candidates: list[Reference] = []
    placements: dict[int, tuple[int, int]] = {}
    for index, row in enumerate(rows):
        data = row.data if row.event in _EVENTS and isinstance(row.data, dict) else {}
        group = _number(data.get("imported_series_id", data.get("import_series_id")), minimum=1)
        file = _number(data.get("imported_file_id", data.get("import_file_id")), minimum=1)
        candidates.append((group, file))
        # Placement events identify a library file rather than a staged row.
        # Require both IDs, in this job, and reject ambiguous or stale links.
        library = _number(data.get("library_file_id"), minimum=1)
        issue = _number(data.get("issue_id"), minimum=1)
        if library and issue:
            placements[index] = (library, issue)
    if placements:
        matches = await session.execute(
            select(
                ImportedFile.library_file_id, ImportedFile.matched_issue_id, ImportedFile.id
            ).where(
                ImportedFile.import_job_id == job_id,
                ImportedFile.library_file_id.in_({pair[0] for pair in placements.values()}),
            )
        )
        unique: dict[tuple[int, int], int | None] = {}
        for library_id, issue_id, file_id in matches:
            if library_id and issue_id:
                pair = (library_id, issue_id)
                unique[pair] = None if pair in unique else file_id
        for index, pair in placements.items():
            group, file = candidates[index]
            match = unique.get(pair)
            candidates[index] = (group, match) if match and file in (None, match) else (None, None)
    return await _references(session, job_id, candidates)


async def events(
    session: AsyncSession, job_id: int, rows: Sequence[ImportJobLog]
) -> list[ImportEvent]:
    refs = await _event_references(session, job_id, rows)
    return [
        ImportEvent(
            id=row.id,
            job_id=job_id,
            logged_at=row.logged_at,
            level=_level(row.level),
            event=_code(row.event, _EVENTS) or "other",
            series_id=series,
            file_id=file,
        )
        for row, (series, file) in zip(rows, refs, strict=True)
    ]


async def _registration(session: AsyncSession, file: ImportedFile) -> RegistrationOutcome | None:
    action = ImportJobAction
    # Compare as text first: a malformed legacy JSON value must not cause a
    # PostgreSQL integer cast error. Only trust an exact numeric ID below.
    rows = (
        await session.scalars(
            select(action)
            .where(
                action.import_job_id == file.import_job_id,
                action.phase == "import",
                action.action_type == "library_file_registered",
                cast(action.payload["imported_file_id"].as_string(), String) == str(file.id),
            )
            .limit(2)
        )
    ).all()
    if len(rows) != 1:
        return None
    payload = rows[0].payload
    if _number(payload.get("imported_file_id"), minimum=1) != file.id:
        return None
    converted = payload.get("converted")
    updated = payload.get("embedded_comicinfo_updated")
    return RegistrationOutcome(
        status=rows[0].status,
        storage_mode=_code(payload.get("storage_mode"), frozenset({"managed", "referenced"})),
        transfer_method=_code(
            payload.get("transfer_method"),
            frozenset({"copy", "move", "hardlink", "leave_in_place"}),
        ),
        converted=converted if type(converted) is bool else None,
        embedded_comicinfo_updated=updated if type(updated) is bool else None,
    )


async def outcome(session: AsyncSession, job: ImportJob, file_id: int) -> FileOutcome:
    row = (
        await session.execute(
            select(ImportedFile, ImportedSeries, pending_issue_choice())
            .join(ImportedSeries, ImportedFile.import_series_id == ImportedSeries.id)
            .where(
                ImportedFile.id == file_id,
                ImportedFile.import_job_id == job.id,
                ImportedSeries.import_job_id == job.id,
            )
        )
    ).first()
    if not row:
        raise NotFoundError("Import file", file_id)
    file, group, pending = row
    record = (await workspace.file_records(session, job, [file], [group]))[0]
    reasons = []
    if record.follow_up:
        if record.status in FOLLOW_UP_FILE_STATUSES:
            reasons.append(record.status.value)
        if pending:
            reasons.append("recovery_pending")
        if record.metadata_write_failed:
            reasons.append("metadata_write")
        if record.misplaced_source:
            reasons.append("misplaced_source")
    metadata = (file.diagnostics or {}).get("comicinfo_enrichment")
    status = None
    if metadata is not None:
        status = (
            _code(
                metadata.get("status") if isinstance(metadata, dict) else None,
                frozenset({"pending", "complete", "failed", "superseded"}),
            )
            or "unknown"
        )
    return FileOutcome(
        file=record,
        registration=await _registration(session, file),
        metadata_write=status,
        follow_up_reasons=reasons,
    )
