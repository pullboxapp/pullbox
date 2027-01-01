"""Saved, offline library review. Publishing either XML document is a separate operation."""

import asyncio
import json
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError, ValidationError
from pullbox.core.issue_numbers import format_issue_number
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.library import LibraryFileStorageMode
from pullbox.schemas.issue_file_metadata import FileMetadataChoices
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, field_domain
from pullbox.services.archive_metadata_binding import (
    lock_archive_metadata_binding,
    require_unowned_metadata_file,
    revalidate_archive_metadata_target,
)
from pullbox.services.archive_metadata_publication import verified_source_digest
from pullbox.services.issue_file_metadata import (
    PreparedFileMetadata,
    file_metadata_error,
    prepare_file_metadata,
)
from pullbox.services.library_refresh import apply_issue
from pullbox.services.metadata_acceptance import ISSUE_LABELS, missing_fields, project_missing
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_sync import pair_review
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.rescan_checksums import current_digest
from pullbox.services.series_sidecar import prepare_series_sidecar
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem
from pullbox.utilities.saved_previews import (
    UNAVAILABLE,
    Analysis,
    AnalysisExecutor,
    Page,
    Result,
    read_page,
)

PAGE_SIZE = 10
_SCALARS = frozenset({"title", "description", "cover_date", "store_date"})
_CHANGED = "The library or file changed. Run a new conflict preview."
_CHECKSUM = "Verify the registered checksum in Integrity Check before choosing a file value."
_ERRORS = (ValueError, OSError, NotFoundError, ValidationError)


async def _checksum(db: AsyncSession, prepared: PreparedFileMetadata) -> str | None:
    file = await db.get(LibraryFile, prepared.preview.file_id)
    return await current_digest(db, file) if file else None


def _fields(prepared: PreparedFileMetadata) -> tuple[list[dict[str, Any]], list[str]]:
    member = prepared.target.binding.metadata.issues[0]
    protected = set(member.overrides)
    if member.baseline:
        protected.update(o.field for o in member.baseline.origins if o.user_override)
    gaps = missing_fields(member, _SCALARS, classified=False)
    choices = []
    fields = []
    for conflict in prepared.preview.conflicts:
        key = conflict.key
        field = key.removeprefix("issue.")
        selectable = key.startswith("issue.") and field in _SCALARS and field not in protected
        if selectable and not getattr(member.values, field) and field not in gaps:
            selectable = False
        options: list[dict[str, Any]] = []
        for option in conflict.options:
            equivalent = next(
                (
                    o
                    for o in options
                    if o["source"] == option.equivalent_to
                    or (o["value"] == option.value and o["selectable"] == option.selectable)
                ),
                None,
            )
            if equivalent:
                equivalent["also"].append(option.source)
                continue
            options.append(
                {
                    "source": option.source,
                    "value": option.value,
                    "selectable": option.selectable,
                    "also": [],
                }
            )
            if (
                selectable
                and option.selectable
                and option.value
                and (option.source != "library" or getattr(member.values, field))
            ):
                choices.append(f"{member.local_id}:{key}:{option.source}")
        fields.append(
            {
                "key": key,
                "label": ISSUE_LABELS.get(field, conflict.label)
                if key.startswith("issue.")
                else conflict.label,
                "options": options,
                "note": conflict.note,
                "protected": field in protected,
            }
        )
    return fields, choices


def _fills(prepared: PreparedFileMetadata) -> list[dict[str, Any]]:
    member = prepared.target.binding.metadata.issues[0]
    fields = missing_fields(
        member, prepared.embedded_fills & {"prices", "description"}, classified=False
    )
    return [
        {
            "key": origin.field,
            "label": "Cover prices" if origin.field == "prices" else ISSUE_LABELS[origin.field],
            "value": ", ".join(p.label() for p in prepared.issue.values.prices or ())
            if origin.field == "prices"
            else str(getattr(prepared.issue.values, origin.field)),
            "source": ", ".join(origin.embedded_documents),
        }
        for origin in prepared.issue.origins
        if origin.field in fields
        and origin.embedded_documents
        and getattr(prepared.issue.values, origin.field)
    ]


async def _issue(db: AsyncSession, iid: int, sid: int) -> dict[str, Any]:
    prepared = await prepare_file_metadata(
        db, iid, automatic_pair=True, check_catalog_count=True, expected_series_id=sid
    )
    preview = prepared.preview
    fields, choices = _fields(prepared)
    review = None if preview.unchanged else pair_review(prepared)
    note = review.reason if review else ""
    fills = _fills(prepared) if prepared.gap_digest else []
    if (
        preview.converts_to_cbz
        or preview.provider_ids
        or preview.publisher_id_removal
        or preview.rating_confirmation
    ):
        choices = []
        fills = []
        note = note or "Check this issue in Edit metadata before choosing values."
    if fields:
        fills = []
    if "credits" in prepared.embedded_fills:
        note = "Review creator credits in Edit metadata to preserve roles and relationships."
    if choices:
        digest = await _checksum(db, prepared)
        await db.commit()
        if (
            not digest
            or (prepared.gap_digest or await verified_source_digest(prepared.target)) != digest
        ):
            choices = []
            note = _CHECKSUM
    if fills:
        choices = [f"{iid}:fill:{f['key']}" for f in fills]
    return {
        "fields": fields,
        "choices": choices,
        "fills": fills,
        "ready": bool(fills),
        "review": bool(fields or note),
        "reason": note,
        "evidence": preview.review_key,
        "optional": bool(preview.optional_summary),
        "sync": bool(preview.changes),
        "file_id": preview.file_id,
    }


async def _inspect(db: AsyncSession, target: int, parent: int | None) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "target": target,
        "ready": False,
        "review": True,
        "applied": False,
        "choices": [],
    }
    try:
        if target < 0:
            receipt["title"] = (
                await db.scalar(select(Series.title).where(Series.id == -target))
                or "Missing series"
            )
            preview = (await prepare_series_sidecar(db, -target)).preview
            blocked = [
                item.reason or "Review series.json."
                for item in preview.targets
                if item.action == "blocked"
            ]
            receipt.update(
                review=bool(blocked), reason=" ".join(dict.fromkeys(blocked)), sync=preview.ready
            )
        else:
            row = (
                await db.execute(
                    select(
                        Series.title,
                        Issue.issue_number_text,
                        Issue.issue_number,
                        Series.id,
                        select(LibraryFile.id)
                        .where(
                            LibraryFile.issue_id == Issue.id,
                            LibraryFile.storage_mode == LibraryFileStorageMode.MANAGED,
                        )
                        .exists(),
                    )
                    .join(Issue, Issue.series_id == Series.id)
                    .where(Issue.id == target)
                )
            ).one_or_none()
            if not row or (parent and row[3] != parent):
                receipt.update(
                    title="Record unavailable",
                    reason="Issue removed or series changed. Check the original selection.",
                    detached=True,
                )
            else:
                receipt["title"] = f"{row[0]} #{row[1] or format_issue_number(row[2])}"
                if not row[4]:
                    receipt.update(review=False, no_file=True)
                else:
                    receipt.update(await _issue(db, target, row[3]))
    except _ERRORS as exc:
        await db.rollback()
        receipt["reason"] = (
            file_metadata_error(exc)
            if target > 0
            else "Check the series folder and series.json in Series Details."
        )
    return receipt


class ManagedMetadataExecutor(AnalysisExecutor):
    # Checkpoint after each archive, including unreadable files.
    batch_size = 1

    # One executor per dispatch. Rebuild the exact scope on resume, too.
    _parents: dict[int, int] | None = None

    async def build_job_context(self, session: Any, job_config: dict[str, Any]) -> dict[str, Any]:
        context = await super().build_job_context(session, job_config)
        if "records" in job_config.get("options", {}):
            records = job_config["options"]["records"]
            self._parents = {iid or -sid: sid for sid, iid in records}
            if not records or len(self._parents) != len(records):
                raise ValueError(UNAVAILABLE)
        return context

    async def targets(self, session: AsyncSession, query: str) -> Iterable[int]:
        if self._parents is not None:
            return self._parents
        rows = await session.execute(
            select(Series.id, Issue.id)
            .join(Issue, Issue.series_id == Series.id)
            .join(LibraryFile, LibraryFile.issue_id == Issue.id)
            .where(
                LibraryFile.storage_mode == LibraryFileStorageMode.MANAGED,
                Series.title.icontains(query, autoescape=True),
            )
            .distinct()
            .order_by(Series.id, Issue.id)
        )
        targets: dict[int, None] = {}
        for sid, iid in rows:
            targets[-sid] = None
            targets[iid] = None
        return targets


class ConflictExecutor(ManagedMetadataExecutor):
    async def analyze(self, session: AsyncSession, targets: list[int]) -> dict[int, dict[str, Any]]:
        return {
            target: await _inspect(
                session, target, self._parents.get(target) if self._parents else None
            )
            for target in targets
        }


CONFLICTS = Analysis(
    "conflicts",
    JobType.METADATA_ENRICHMENT,
    "Review metadata conflicts",
    ConflictExecutor,
    "/utilities/reconcile-metadata?conflict_run={job_id}#metadata-conflicts",
    unit="records",
)


async def refresh_records(db: AsyncSession, owner: int, run: str) -> list[tuple[int, int]]:
    from pullbox.services.enrichment_jobs import owned_job

    source = await owned_job(db, run, owner)
    if not source or source.state != JobState.COMPLETED or not source.completed_items:
        raise ValueError(UNAVAILABLE)
    config = json.loads(source.config)
    if config.get("mode") != "apply" or any(
        config.get(k)
        for k in (
            "character_profiles",
            "creator_profiles",
            "character_appearances",
            "creator_credits",
            "preview_kind",
        )
    ):
        raise ValueError(UNAVAILABLE)
    records = []
    targets = config["targets"]
    rows = await db.execute(
        select(UtilityJobItem.item_index, UtilityJobItem.after_state)
        .where(UtilityJobItem.job_id == source.id, UtilityJobItem.state == ItemState.COMPLETED)
        .order_by(UtilityJobItem.item_index)
    )
    for index, raw in rows:
        if index < 0 or index >= len(targets):
            raise ValueError(UNAVAILABLE)
        target = targets[index]
        sid = target.get("series_id", config.get("series_id"))
        iid = target.get("id")
        if not sid or iid is None or json.loads(raw or "{}").get("target") != iid:
            raise ValueError(UNAVAILABLE)
        records.append((sid, iid))
    if len(set(records)) != source.completed_items:
        raise ValueError(UNAVAILABLE)
    return records


async def from_refresh(db: AsyncSession, owner: int, name: str, run: str) -> UtilityJob:
    records = await refresh_records(db, owner, run)
    return await CONFLICTS.enqueue(
        db, owner, name, "Updated by Refresh", options={"refresh": run, "records": records}
    )


async def open_page(
    db: AsyncSession,
    owner: int,
    run: str,
    *,
    page: int = 1,
    result: Result = "all",
    lock: bool = False,
) -> Page:
    job = await CONFLICTS.find(db, owner, run, lock=lock)
    if not job:
        raise ValueError(UNAVAILABLE)
    return await read_page(db, job, page, PAGE_SIZE, result, "asc", lock=lock)


def receipts(snapshot: Page) -> list[dict[str, Any]]:
    rows = []
    for item in snapshot.rows:
        row = json.loads(item.after_state or "{}")
        if not row.get("target") or row["target"] != json.loads(item.before_state or "{}").get(
            "target"
        ):
            raise ValueError(UNAVAILABLE)
        rows.append(row)
    return rows


def _selection(
    snapshot: Page, token: str, selected: list[str]
) -> tuple[UtilityJobItem, dict[str, Any]]:
    for item, row in zip(snapshot.rows, receipts(snapshot), strict=True):
        if not row["applied"] and selected and selected[0] in row["choices"]:
            snapshot.verify(token, selected, tuple(row["choices"]))
            if len({code.split(":")[1] for code in selected}) != len(selected) and not row["ready"]:
                raise ValueError(UNAVAILABLE)
            return item, row
    raise ValueError(UNAVAILABLE)


def _decisions(prepared: PreparedFileMetadata, choices: FileMetadataChoices) -> MetadataSnapshot:
    # A deliberate decision, including Keep library, is an override. Do not copy
    # projected XML-only fields, other corrections or new identities to the baseline.
    member = prepared.target.binding.metadata.issues[0]
    base = member.baseline or MetadataSnapshot(
        entity_kind=prepared.issue.entity_kind, identities=member.identities, values=member.values
    )
    origins = {o.field: o for o in base.origins}
    values = {}
    for key, source in choices.items():
        field = key.removeprefix("issue.")
        if field not in _SCALARS or not any(
            c.key == key and c.selected == source for c in prepared.preview.conflicts
        ):
            raise ValueError(_CHANGED)
        value = getattr(member.values if source == "library" else prepared.issue.values, field)
        if not value:
            raise ValueError(_CHANGED)
        values[field] = value
        origins[field] = FieldOrigin(
            field=field,
            domain=field_domain(base.entity_kind, field),
            observed_at=datetime.now(UTC),
            user_override=True,
            copied_from=None if source == "library" else source,
        )
    return base.model_copy(
        update={"values": base.values.model_copy(update=values), "origins": tuple(origins.values())}
    )


async def resolve(
    db: AsyncSession,
    owner: int,
    run: str,
    token: str,
    selected: list[str],
    *,
    page: int = 1,
    result: Result = "all",
) -> tuple[int, int]:
    """Save one record atomically, returning its unfiltered page and target for the receipt."""
    snapshot = await open_page(db, owner, run, page=page, result=result)
    _, saved = _selection(snapshot, token, selected)
    iid = saved["target"]
    # Never keep a write transaction open during archive I/O.
    await db.commit()
    try:
        original = await prepare_file_metadata(
            db, iid, automatic_pair=True, check_catalog_count=True
        )
        if (
            original.preview.review_key != saved["evidence"]
            or original.preview.file_id != saved["file_id"]
        ):
            raise ValueError(_CHANGED)
        choices: FileMetadataChoices = {}
        if saved["ready"]:
            fields = {code.split(":")[2] for code in selected}
            if not fields.issubset({item["key"] for item in _fills(original)}):
                raise ValueError(_CHANGED)
            updated = project_missing(
                original.target.binding.metadata.issues[0], original.issue, frozenset(fields)
            )
            digest = original.gap_digest
        else:
            _, available = _fields(original)
            if not set(selected).issubset(available):
                raise ValueError(_CHANGED)
            choices = cast(
                "FileMetadataChoices",
                {key: source for _, key, source in (code.split(":") for code in selected)},
            )
            fields = {key.removeprefix("issue.") for key in choices}
            resolved = await prepare_file_metadata(
                db, iid, automatic_pair=True, check_catalog_count=True, choices=choices
            )
            if resolved.target != original.target:
                raise ValueError(_CHANGED)
            updated = _decisions(resolved, choices)
            digest = await verified_source_digest(original.target)
    except _ERRORS as exc:
        raise ValueError(_CHANGED) from exc

    async with metadata_write_scope(db):
        current = await open_page(db, owner, run, page=page, result=result, lock=True)
        item, row = _selection(current, token, selected)
        await lock_archive_metadata_binding(db, original.target.binding)
        await revalidate_archive_metadata_target(db, original.target)
        await require_unowned_metadata_file(db, original.preview.file_id)
        await asyncio.to_thread(original.target.check_unchanged)
        if not digest or digest != await _checksum(db, original):
            raise ValueError(_CHANGED)
        issue = await db.get(Issue, iid)
        if not issue:
            raise ValueError(_CHANGED)
        member = original.target.binding.metadata.issues[0]
        apply_issue(issue, updated.values, fields)
        await save_metadata_baselines(
            db,
            [MetadataBaselineWrite(iid, updated, member.baseline_revision)],
            workflow="reconcile",
        )
        remaining = [field["label"] for field in row["fields"] if field["key"] not in choices]
        remaining.extend(f["label"] for f in row["fills"] if f["key"] not in fields)
        note = row["reason"] if saved["ready"] else ""
        row.update(
            applied=True,
            review=bool(remaining or note),
            remaining=remaining,
            reason=note,
            ready=False,
            choices=[],
            decisions=selected,
            # Evidence for a later, independent Synchronize preview, not write permission.
            series_id=original.target.binding.metadata.series.local_id,
            source_digest=digest,
            accepted_revision=member.baseline_revision + 1,
        )
        item.after_state = json.dumps(row)
        await db.flush()
        return item.item_index // PAGE_SIZE + 1, iid
