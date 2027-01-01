"""Offline, explicitly approved projection of library records into managed files."""

import asyncio
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError, ValidationError
from pullbox.core.file_safety import get_archive_size_limit_bytes
from pullbox.core.issue_numbers import format_issue_number
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.library import FileFormat, LibraryFileStorageMode
from pullbox.schemas.issue_file_metadata import FileMetadataChoices
from pullbox.services import metadata_conflicts
from pullbox.services.archive_metadata_publication import verified_source_digest
from pullbox.services.issue_file_metadata import (
    PreparedFileMetadata,
    file_metadata_error,
    prepare_file_metadata,
    write_file_metadata,
)
from pullbox.services.metadata_sync import pair_review
from pullbox.services.metadata_sync_exemption import approval_matches
from pullbox.services.metadata_sync_size import measure_size_review
from pullbox.services.rescan_checksums import current_digest
from pullbox.services.series_sidecar import prepare_series_sidecar, write_series_sidecar
from pullbox.utilities.base_executor import ItemResult, ProcessedItem
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem
from pullbox.utilities.saved_previews import UNAVAILABLE, Analysis, Page, Result, read_page

PAGE_SIZE = 10
type Destination = Literal["both", "comics", "series"]
_CHANGED = "This record or file changed. Preview synchronization again."
_REVIEW = "Resolve the library differences in Reconcile or Edit metadata first."
_SCALARS = frozenset({"issue.title", "issue.description", "issue.cover_date", "issue.store_date"})


class Projection(BaseModel):
    """Server-only, immutable approval for one exact destination."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    target: int
    series_id: int = Field(gt=0)
    review_key: str = Field(pattern="^[a-f0-9]{64}$")
    file_id: int | None = Field(default=None, gt=0)
    digest: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")
    fields: tuple[str, ...] = ()

    def choices(self) -> FileMetadataChoices:
        if not set(self.fields) <= _SCALARS:
            raise ValueError(UNAVAILABLE)
        return cast("FileMetadataChoices", dict.fromkeys(self.fields, "library"))


def projection_review(plan: PreparedFileMetadata, fields: tuple[str, ...]) -> str:
    view = plan.preview
    member = plan.target.binding.metadata.issues[0]
    if (
        plan.library_only
        or plan.embedded_fills
        or view.provider_ids
        or view.credit_removals
        or view.rating_confirmation
        or view.publisher_id_removal
        or plan.recovered_rating
    ):
        return _REVIEW
    if view.converts_to_cbz or not view.ready or len(view.changes) >= 200:
        return _REVIEW
    if fields:
        locked = (
            {f"issue.{o.field}" for o in member.baseline.origins if o.user_override}
            if member.baseline
            else set()
        )
        confirmed = {c.key for c in view.conflicts if c.selected == "library"}
        if not set(fields) <= (_SCALARS & locked & confirmed):
            return _CHANGED
        for key in fields:
            attr = key.removeprefix("issue.")
            if getattr(plan.issue.values, attr) != getattr(member.values, attr):
                return _CHANGED
    review = pair_review(plan, reviewed_fields=frozenset(fields))
    return review.reason if review else ""


async def _comic(
    db: AsyncSession, row: dict[str, Any], parent: int | None, proof: dict[str, Any]
) -> None:
    iid = row["target"]
    data = (
        await db.execute(
            select(Series.title, Series.id, Issue.issue_number_text, Issue.issue_number)
            .join(Issue, Issue.series_id == Series.id)
            .where(Issue.id == iid)
        )
    ).one_or_none()
    if not data or (parent and parent != data[1]):
        raise ValueError(_CHANGED)
    title, sid, number, numeric = data
    row["title"] = f"{title} #{number or format_issue_number(numeric)}"
    files = (
        await db.scalars(select(LibraryFile).where(LibraryFile.issue_id == iid).limit(2))
    ).all()
    if (
        len(files) != 1
        or files[0].storage_mode != LibraryFileStorageMode.MANAGED
        or files[0].file_format != FileFormat.CBZ
    ):
        row["reason"] = (
            "Requires one managed CBZ. Other formats, references and ambiguous copies are skipped."
        )
        return
    file = files[0]
    row["file"] = file.file_name
    digest = await current_digest(db, file)
    if not digest:
        row["reason"] = "Verify the registered checksum in Integrity Check first."
        return
    plan = await prepare_file_metadata(
        db, iid, automatic_pair=True, check_catalog_count=True, expected_series_id=sid
    )
    if plan.preview.file_id != file.id:
        raise ValueError(_CHANGED)
    limit = await get_archive_size_limit_bytes(db)
    await db.commit()
    if (plan.gap_digest or await verified_source_digest(plan.target)) != digest:
        row["reason"] = "File checksum changed. Review the file in Integrity Check."
        return
    member = plan.target.binding.metadata.issues[0]
    fields: tuple[str, ...] = ()
    if (
        proof
        and proof.get("digest") == digest
        and proof.get("revision") == member.baseline_revision
        and proof.get("file_id") == file.id
    ):
        conflicts = {c.key for c in plan.preview.conflicts}
        fields = tuple(key for key in proof["fields"] if key in conflicts and key in _SCALARS)
    if fields:
        # Only the exact captured decision may settle a conflict, never a lock by itself.
        resolved = await prepare_file_metadata(
            db,
            iid,
            choices=cast("FileMetadataChoices", dict.fromkeys(fields, "library")),
            automatic_pair=True,
            check_catalog_count=True,
            expected_series_id=sid,
        )
        if resolved.target != plan.target:
            raise ValueError(_CHANGED)
        plan = resolved
    view = plan.preview
    if view.unchanged and not view.conflicts and not plan.embedded_fills and not plan.library_only:
        row.update(current=True, review=False)
        return
    if reason := projection_review(plan, fields):
        row["reason"] = reason
        return
    if (
        not approval_matches(file, plan.target.binding, digest, limit)
        and await asyncio.to_thread(measure_size_review, plan.target, view.review_key, limit)
        is not None
    ):
        row["reason"] = "The expanded archive exceeds the size limit. Review this file separately."
        return
    row.update(
        ready=True,
        review=False,
        changes=[c.model_dump() for c in view.changes],
        plan=Projection(
            target=iid,
            series_id=sid,
            file_id=file.id,
            digest=digest,
            review_key=view.review_key,
            fields=fields,
        ).model_dump(mode="json"),
    )


async def _series(db: AsyncSession, row: dict[str, Any]) -> None:
    sid = -row["target"]
    row["title"] = await db.scalar(select(Series.title).where(Series.id == sid)) or "Missing series"
    view = (await prepare_series_sidecar(db, sid)).preview
    if not view.targets:
        row["reason"] = "No eligible managed folder."
        return
    row["folders"] = [
        {"name": Path(t.directory).name, "action": t.action, "changes": t.changes}
        for t in view.targets
    ]
    if blocked := next((t for t in view.targets if t.action == "blocked"), None):
        row["reason"] = blocked.reason or "Check series.json and the managed folder."
    elif not view.ready:
        row.update(current=True, review=False)
    else:
        row.update(
            ready=True,
            review=False,
            plan=Projection(target=-sid, series_id=sid, review_key=view.review_key).model_dump(
                mode="json"
            ),
        )


class SyncExecutor(metadata_conflicts.ManagedMetadataExecutor):
    async def build_job_context(self, session: Any, job_config: dict[str, Any]) -> dict[str, Any]:
        self._destination = job_config["options"]["destination"]
        self._decisions = job_config["options"].get("decisions", {})
        return await super().build_job_context(session, job_config)

    async def targets(self, session: AsyncSession, query: str) -> Iterable[int]:
        records = await super().targets(session, query)
        return [
            pk
            for pk in records
            if self._destination == "both" or (pk > 0) == (self._destination == "comics")
        ]

    async def analyze(self, session: AsyncSession, targets: list[int]) -> dict[int, dict[str, Any]]:
        result = {}
        for pk in targets:
            row: dict[str, Any] = {
                "target": pk,
                "title": "Unavailable",
                "ready": False,
                "current": False,
                "review": True,
                "applied": False,
                "reason": "",
            }
            try:
                if pk < 0:
                    await _series(session, row)
                else:
                    await _comic(
                        session,
                        row,
                        self._parents.get(pk) if self._parents else None,
                        self._decisions.get(str(pk), {}),
                    )
            except (ValueError, OSError, NotFoundError, ValidationError) as exc:
                await session.rollback()
                row["reason"] = (
                    file_metadata_error(exc)
                    if pk > 0
                    else "Check the series link and series.json in Series Details."
                )
            result[pk] = row
        return result


SYNC = Analysis(
    "synchronize",
    JobType.METADATA_ENRICHMENT,
    "Preview metadata synchronization",
    SyncExecutor,
    "/utilities/synchronize-metadata?run={job_id}",
    unit="records",
)


async def enqueue(
    db: AsyncSession,
    owner: int,
    name: str,
    query: str = "",
    *,
    destination: Destination = "both",
    refresh_run: str | None = None,
    reconcile_run: str | None = None,
) -> UtilityJob:
    options: dict[str, Any] = {"destination": destination}
    if refresh_run and reconcile_run:
        raise ValueError(UNAVAILABLE)
    if refresh_run:
        query = "Updated by Refresh"
        options.update(
            records=await metadata_conflicts.refresh_records(db, owner, refresh_run),
            refresh=refresh_run,
        )
    if reconcile_run:
        query = "Decisions saved in Reconcile"
        job = await metadata_conflicts.CONFLICTS.find(db, owner, reconcile_run)
        if not job or job.state != JobState.COMPLETED or job.failed_items or job.skipped_items:
            raise ValueError(UNAVAILABLE)
        records = []
        decisions = {}
        rows = await db.stream(
            select(UtilityJobItem.before_state, UtilityJobItem.after_state).where(
                UtilityJobItem.job_id == job.id, UtilityJobItem.state == ItemState.COMPLETED
            )
        )
        async for before, after in rows:
            row = json.loads(after or "{}")
            if not row.get("applied"):
                continue
            iid = row["target"]
            if (
                iid <= 0
                or json.loads(before or "{}").get("target") != iid
                or not row.get("series_id")
            ):
                raise ValueError(UNAVAILABLE)
            records.append((row["series_id"], iid))
            decisions[str(iid)] = {
                "digest": row["source_digest"],
                "revision": row["accepted_revision"],
                "file_id": row["file_id"],
                "fields": [code.split(":")[1] for code in row["decisions"]],
            }
        if not records:
            raise ValueError(UNAVAILABLE)
        options.update(records=records, reconcile=reconcile_run, decisions=decisions)
    return await SYNC.enqueue(db, owner, name, query, options=options)


async def open_page(
    db: AsyncSession,
    owner: int,
    run: str,
    *,
    page: int = 1,
    result: Result = "all",
    lock: bool = False,
) -> Page:
    job = await SYNC.find(db, owner, run, lock=lock)
    if not job:
        raise ValueError(UNAVAILABLE)
    return await read_page(db, job, page, PAGE_SIZE, result, "asc", lock=lock)


receipts = metadata_conflicts.receipts


async def queue_writes(
    db: AsyncSession,
    owner: int,
    name: str,
    run: str,
    token: str,
    selected: list[str],
    *,
    page: int = 1,
    result: Result = "all",
) -> UtilityJob:
    from pullbox.services.library_mutation_coordination import lock_file_mutation_admission
    from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation
    from pullbox.utilities.job_queue import JobQueueManager

    # SQLite ignores FOR UPDATE. Serialize approval before reading the signed page.
    await lock_file_mutation_admission(db)
    await ensure_no_active_import_file_mutation(db)
    snapshot = await open_page(db, owner, run, page=page, result=result, lock=True)
    rows = receipts(snapshot)
    allowed = tuple(str(r["target"]) for r in rows if r["ready"] and not r["applied"])
    snapshot.verify(token, selected, allowed)
    chosen = [
        (item, row)
        for item, row in zip(snapshot.rows, rows, strict=True)
        if str(row["target"]) in selected
    ]
    targets = []
    for _, row in chosen:
        plan = Projection.model_validate(row["plan"])
        if plan.target != row["target"]:
            raise ValueError(UNAVAILABLE)
        targets.append(row["plan"])
    job = await JobQueueManager.create_job(
        db,
        JobType.FILE_METADATA,
        "Synchronize library metadata",
        {"library_sync": targets, "preview_id": run, "owner": owner},
        name,
    )
    for index, (item, row) in enumerate(chosen):
        row.update(applied=True, ready=False, write_job=job.id, write_index=index)
        item.after_state = json.dumps(row)
    await db.flush()
    return job


async def run_projection(
    item: dict[str, Any],
    config: dict[str, Any],
    context: dict[str, Any],
    check_control: Any,
    progress: Any,
    job_id: str,
) -> ProcessedItem:
    target = Projection.model_validate(config["library_sync"][item["target_index"]])
    factory = context["factory"]
    ids = {
        "run_id": job_id,
        "preview_id": config["preview_id"],
        "series_id": target.series_id,
        "phase": "sidecars" if target.target < 0 else "files",
    }
    if target.target > 0:
        ids.update(issue_id=target.target, library_file_id=target.file_id)
    await check_control()
    try:
        if target.target < 0:
            async with factory() as db:
                report = await write_series_sidecar(db, target.series_id, target.review_key)
            if any(t.action == "blocked" for t in report.targets):
                raise OSError
            outcome = "written"
        else:
            if not target.digest or not target.file_id:
                raise ValueError(_CHANGED)
            outcome = await write_file_metadata(
                factory,
                target.target,
                target.review_key,
                UUID(item["id"]),
                limit=context["limit"],
                check_control=check_control,
                progress=progress,
                job_id=job_id,
                automatic_pair=True,
                choices=target.choices(),
                projection_digest=target.digest,
            )
    except (ValueError, NotFoundError, ValidationError, OSError) as exc:
        code = getattr(exc, "code", "")
        stale = isinstance(exc, ValueError) and (
            not code
            or code
            in {
                "file_changed",
                "source_changed",
                "target_missing",
                "binding_changed",
                "approval_changed",
                "choices_changed",
            }
        )
        reason = (
            _CHANGED
            if stale
            else (
                "Check series.json and the folder permissions. Preview again."
                if target.target < 0
                else file_metadata_error(exc)
            )
        )
        return ProcessedItem(
            item["id"],
            ItemResult.SKIPPED if stale else ItemResult.FAILED,
            after_state={"outcome": "attention", "reason": reason},
            error_message=None if stale else reason,
            warning_message=reason if stale else None,
            log_entries=[
                (
                    "WARNING" if stale else "ERROR",
                    reason,
                    {**ids, "error_code": code or "sync_review"},
                )
            ],
        )
    return ProcessedItem(
        item["id"],
        ItemResult.COMPLETED,
        after_state={"outcome": outcome},
        log_entries=[("INFO", "Synchronized library metadata.", {**ids, "outcome": outcome})],
    )


async def results(db: AsyncSession, snapshot: Page) -> tuple[list[dict[str, Any]], bool]:
    """Refresh only visible receipts. A queued selection is not a successful write."""
    rows = receipts(snapshot)
    keys = [(r["write_job"], r["write_index"]) for r in rows if r["applied"]]
    if not keys:
        return rows, False
    from sqlalchemy import tuple_

    from pullbox.utilities.job_outcomes import job_url

    jobs = {
        job.id: job
        for job in await db.scalars(
            select(UtilityJob).where(
                UtilityJob.id.in_([key[0] for key in keys]),
                UtilityJob.job_type == JobType.FILE_METADATA,
            )
        )
    }
    items = {
        (item.job_id, item.item_index): item
        for item in await db.scalars(
            select(UtilityJobItem).where(
                tuple_(UtilityJobItem.job_id, UtilityJobItem.item_index).in_(keys)
            )
        )
    }
    live = False
    for row in rows:
        if not row["applied"]:
            continue
        key = row["write_job"]
        if not (job := jobs.get(key)):
            row["status"] = "History unavailable"
            continue
        live |= not job.is_terminal and job.state != JobState.PAUSED
        row["url"] = job_url(job)
        row["status"] = job.state.title() if not job.is_terminal else "Not written"
        if item := items.get((key, row["write_index"])):
            if item.state == ItemState.COMPLETED:
                row["status"] = "Written"
            elif item.state in {ItemState.FAILED, ItemState.SKIPPED}:
                row["status"] = "Needs review"
                row["reason"] = (
                    json.loads(item.after_state or "{}").get("reason")
                    or "Check the job in History."
                )
    return rows, live
