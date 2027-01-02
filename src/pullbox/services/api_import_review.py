"""Recheck exactly one database-only import decision under the job lock."""

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.composition.services import build_import_control_service
from pullbox.core.config_resolver import get_application_secret
from pullbox.core.exceptions import PullboxError, ValidationError
from pullbox.models.import_job import ImportedFile as File
from pullbox.models.import_job import ImportedFileStatus, ImportJobLog, ImportSeriesStatus
from pullbox.models.import_job import ImportedSeries as Group
from pullbox.models.import_job import ImportJob as Job
from pullbox.models.library import LibraryRoot
from pullbox.models.story_arc_import import ImportedStoryArc as Arc
from pullbox.models.story_arc_import import ImportedStoryArcEntry as Entry
from pullbox.schemas.api_imports import (
    ConfirmReview,
    ImportReview,
    RecoveryPreview,
    ReviewAction,
    ReviewRequest,
)
from pullbox.schemas.import_job import OrphanRecoveryDecision
from pullbox.services import api_import_matches as matches
from pullbox.services import api_imports as workspace
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.import_counters import recompute_file_counters
from pullbox.services.import_job_archive import set_import_job_archived
from pullbox.services.import_orphans import apply_orphan_recovery_decisions
from pullbox.services.import_story_arc_review import update_import_story_arc_decision

_EFFECTS: dict[ReviewAction, str] = {
    "match_series": "Link the group to this series. Leave every file unmatched and unselected.",
    "match_file": "Match only this staged file. Select it separately before importing it.",
    "select_series": "Change this series selection. Keep individual file exclusions.",
    "select_file": "Change only this file choice. Keep the parent series selection.",
    "select_arc": "Change only the staged arc and its chapter choices. No library arc is changed.",
    "dismiss": "Dismiss this unmatched series without deleting its history or files.",
    "dismiss_file": "Skip this unmatched file only. Leave its source and all other choices intact.",
    "archive": "Hide this finished job from normal history. Preserve import and rollback records.",
    "restore": "Return this archived job to normal history without restarting it.",
}


def conflict() -> PullboxError:
    return PullboxError(
        "Review the current import and preview this action again.", "IMPORT_REVIEW_CHANGED", 409
    )


def revision(*values: object) -> str:
    return hashlib.sha256(
        json.dumps(values, sort_keys=True, default=str, separators=(",", ":")).encode()
    ).hexdigest()


def row_digest(row: Job | Group | File | Arc | Entry | LibraryRoot) -> str:
    # Keep source identity and diagnostics inside the digest, never in the public token.
    return revision({c.name: getattr(row, c.name) for c in row.__table__.columns})


async def review_job(session: AsyncSession, job_id: int, *, lock: bool) -> Job:
    if lock:
        # Also take a writer lock on SQLite, where SELECT FOR UPDATE is ignored.
        await session.execute(update(Job).where(Job.id == job_id).values(updated_at=Job.updated_at))
    return await workspace.require_job(session, job_id)


async def _group_review(
    session: AsyncSession, job: Job, request: ReviewRequest, review: ImportReview, lock: bool
) -> list[str]:
    group_id = request.series_id
    if request.file_id:
        group_id = await session.scalar(
            select(File.import_series_id).where(
                File.id == request.file_id, File.import_job_id == job.id
            )
        )
    query = select(Group).where(Group.id == group_id, Group.import_job_id == job.id)
    group = await session.scalar(query.with_for_update() if lock else query)
    if not group:
        raise conflict()
    record = (await workspace.series_records(session, job, [group]))[0]
    review.series = record
    proof = [row_digest(group)]
    files = select(File).where(File.import_series_id == group.id).order_by(File.id)
    if request.file_id:
        files = files.where(File.id == request.file_id)
    if request.action == "select_series":
        files = files.where(
            File.status.in_([ImportedFileStatus.MATCHED, ImportedFileStatus.CONFIRMED])
        )
    if lock:
        files = files.with_for_update()
    if request.file_id:
        file = await session.scalar(files)
        if not file or file.import_job_id != job.id:
            raise conflict()
        item = (await workspace.file_records(session, job, [file], [group]))[0]
        if request.action not in item.actions or request.selected == item.selected:
            raise conflict()
        review.file = item
        review.affected_files = 1
        return [*proof, row_digest(file)]
    if request.action not in record.actions:
        raise conflict()
    if request.action == "select_series" and request.selected == record.selected:
        raise conflict()
    # The group may contain many files. Stream evidence rather than retaining its ORM graph.
    digest = hashlib.sha256()
    rows = await session.stream_scalars(files.execution_options(yield_per=100))
    try:
        async for member in rows:
            if member.import_job_id != job.id:
                raise conflict()
            digest.update(row_digest(member).encode())
            if request.action == "select_series":
                review.affected_files += int(workspace.chosen(member, group))
            elif request.action == "match_series":
                if not workspace.unmatched_file(member):
                    raise conflict()
                review.affected_files += 1
            elif (
                member.status == ImportedFileStatus.NO_MATCH
                and group.status == ImportSeriesStatus.IMPORTED
            ):
                if member.library_file_id or member.matched_issue_id or member.conflict_group_id:
                    raise conflict()
                review.file = (await workspace.file_records(session, job, [member], [group]))[0]
                review.affected_files += 1
    finally:
        await rows.close()
    if request.action == "select_series" and request.selected and not review.affected_files:
        raise conflict()
    if request.action == "dismiss" and group.status == ImportSeriesStatus.IMPORTED:
        if not review.affected_files or review.affected_files != group.files_no_match:
            raise conflict()
        review.effect = "Skip only unmatched files in this imported series. Keep all saved copies."
    return [*proof, digest.hexdigest()]


async def _arc_review(
    session: AsyncSession, job: Job, request: ReviewRequest, review: ImportReview, lock: bool
) -> list[str]:
    query = select(Arc).where(Arc.import_job_id == job.id, Arc.id == request.arc_id)
    arc = await session.scalar(query.with_for_update() if lock else query)
    if not arc:
        raise conflict()
    entries = select(Entry).where(Entry.imported_story_arc_id == arc.id).order_by(Entry.id)
    chapters = (await session.scalars(entries.with_for_update() if lock else entries)).all()
    record = (await workspace.arc_records(session, job, [arc]))[0]
    if request.action not in record.actions or record.selected == request.selected or not chapters:
        raise conflict()
    review.arc = record
    return [row_digest(arc), *(row_digest(chapter) for chapter in chapters)]


async def preview(
    session: AsyncSession, job_id: int, key: ApiPrincipal, request: ReviewRequest
) -> ImportReview:
    review, _ = await _review(session, job_id, key, request)
    return review


async def _review(
    session: AsyncSession, job_id: int, key: ApiPrincipal, request: ReviewRequest
) -> tuple[ImportReview, dict[str, Any] | None]:
    confirmation = request.confirmation if isinstance(request, ConfirmReview) else None
    lock = confirmation is not None
    job = await review_job(session, job_id, lock=lock)
    review = ImportReview(
        job_id=job_id,
        action=request.action,
        effect=_EFFECTS[request.action],
        selected=request.selected,
        affected_files=0,
        confirmation="",
    )
    proof = [row_digest(job)]
    scope = None
    if request.action in ("archive", "restore"):
        summary = (await workspace.job_records(session, [job]))[0]
        if request.action not in summary.actions:
            raise conflict()
        review.job = summary
    elif request.action == "select_arc":
        proof.extend(await _arc_review(session, job, request, review, lock))
    else:
        proof.extend(await _group_review(session, job, request, review, lock))
        if request.action in {"match_series", "match_file"}:
            try:
                scope = await matches.prepare(session, job, request, review, key.user_id, lock=lock)
            except ValidationError as exc:
                raise conflict() from exc
            proof.append(revision(scope))
    bind_review(key, review, proof, confirmation)
    return review, scope


def bind_review(
    key: ApiPrincipal,
    review: ImportReview | RecoveryPreview,
    proof: list[str],
    confirmation: str | None,
    *,
    salt: str = "api-v2-import-review",
) -> None:
    signature = revision(key.user_id, key.key_id, review.model_dump(mode="json"), proof)
    signer = URLSafeTimedSerializer(get_application_secret(), salt=salt)
    if confirmation is not None:
        try:
            if signer.loads(confirmation, max_age=600) != signature:
                raise conflict()
        except BadData as exc:
            raise conflict() from exc
    else:
        review.confirmation = signer.dumps(signature)


async def _dismiss_file(session: AsyncSession, job: Job, file_id: int) -> None:
    file = await session.get(File, file_id)
    group = await session.get(Group, file.import_series_id) if file else None
    if not file or not group or group.import_job_id != job.id or file.import_job_id != job.id:
        raise conflict()
    apply_orphan_recovery_decisions(
        item=group,
        files=[file],
        decisions=[OrphanRecoveryDecision(imported_file_id=file.id, action="skip")],
        cv_id_to_issue={},
    )
    file.include_in_import = False
    await session.flush()
    await recompute_file_counters(session, job, series_ids=[group.id])
    session.add(
        ImportJobLog(
            import_job_id=job.id,
            level="INFO",
            event="import_file_dismissed",
            message="Dismissed one unmatched file. Source preserved.",
            data={"imported_series_id": group.id, "imported_file_id": file.id},
        )
    )


async def apply(
    session: AsyncSession, job_id: int, key: ApiPrincipal, request: ConfirmReview
) -> None:
    review, scope = await _review(session, job_id, key, request)
    job = await workspace.require_job(session, job_id)
    if scope is not None:
        await matches.apply(session, review, scope, key.user_id)
        job.updated_at = datetime.now(UTC)
        return
    service = build_import_control_service()
    if request.action in ("archive", "restore"):
        await set_import_job_archived(session, job_id, archived=request.action == "archive")
    elif request.action == "select_arc" and request.arc_id:
        await update_import_story_arc_decision(
            session,
            job_id,
            request.arc_id,
            action="select" if request.selected else "skip",
            proposed_story_arc_id=None,
        )
    elif request.action == "dismiss" and request.series_id:
        await service.dismiss_orphan(session, request.series_id)
    elif request.action == "dismiss_file" and request.file_id:
        await _dismiss_file(session, job, request.file_id)
    elif request.action == "select_series" and request.series_id:
        await service.update_series_selection(
            session, job_id, request.series_id, include_in_import=bool(request.selected)
        )
    elif request.action == "select_file" and request.file_id:
        await service.update_file_selection(
            session, job_id, request.file_id, include_in_import=bool(request.selected)
        )
    else:
        raise conflict()
    # SQLite server timestamps have second precision. Invalidate even a rapid archive/restore.
    job.updated_at = datetime.now(UTC)
