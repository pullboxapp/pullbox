"""Guard file repairs with current ownership, without replaying metadata history."""

import hashlib
import json
from collections.abc import Iterable
from itertools import batched
from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import ValidationError
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication as Publication
from pullbox.models.issue_variant import IssueCoverRecovery, LibraryFileVariant
from pullbox.models.library_conversion import LibraryConversion
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.story_arc import IssueStoryArc, StoryArc

_CHANGED = "The file, metadata links or ownership changed. Run DB Check preview again."
_JOURNALS: tuple[type[Publication | LibraryConversion], ...] = (Publication, LibraryConversion)


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


async def bindings(
    db: AsyncSession, issues: Iterable[int], *, correcting_root: bool = False
) -> dict[int, str]:
    """Batch by issue. Ignore descriptive changes and unrelated series siblings."""
    proofs: dict[int, str] = {}
    for group in batched(sorted(set(issues)), 400):
        proof: dict[int, list[Any]] = {}
        owner = func.coalesce(LibraryFile.issue_id, LibraryFile.copy_issue_id)
        file = LibraryFile
        cover = LibraryFileVariant
        recovery = IssueCoverRecovery
        chapter = IssueStoryArc
        queries: list[Select[*tuple[Any, ...]]] = [
            select(
                Issue.id,
                Issue.created_at,
                Issue.status,
                Issue.manual_skip,
                Issue.issue_number,
                Issue.issue_number_text,
                Issue.comicvine_id,
                Issue.issue_type,
                Series.id,
                Series.created_at,
                Series.path,
                # A series root may already have been corrected by this same job.
                *([] if correcting_root else [Series.library_root_id]),
                Series.comicvine_id,
                Series.series_type,
                Series.monitored,
            )
            .join(Series, Series.id == Issue.series_id)
            .where(Issue.id.in_(group)),
            select(
                owner,
                file.id,
                file.created_at,
                file.issue_id,
                file.copy_issue_id,
                file.storage_mode,
                file.file_path,
                file.library_root_id,
                file.file_hash,
                file.source_signature,
                file.naming_snapshot,
                file.match_confidence,
                file.file_modified_at,
                file.file_size,
                file.page_count,
                cover.id,
                cover.variant_id,
                cover.revision,
                cover.placement,
                cover.evidence,
            )
            .outerjoin(cover, cover.library_file_id == file.id)
            .where((file.issue_id.in_(group)) | (file.copy_issue_id.in_(group)))
            .order_by(file.id),
            select(
                recovery.issue_id,
                recovery.id,
                recovery.variant_id,
                recovery.file_hash,
                recovery.evidence,
            ).where(recovery.issue_id.in_(group)),
            select(
                chapter.issue_id,
                chapter.id,
                chapter.story_arc_id,
                chapter.sequence_number,
                chapter.resolution_state,
                chapter.sync_eligible,
                chapter.source_issue_id,
                StoryArc.revision,
            )
            .join(StoryArc, StoryArc.id == chapter.story_arc_id)
            .where(chapter.issue_id.in_(group), StoryArc.lifecycle == "active")
            .order_by(chapter.id),
        ]
        for link, field in (
            (IssueExternalIdentity, IssueExternalIdentity.issue_id == Issue.id),
            (SeriesExternalIdentity, SeriesExternalIdentity.series_id == Issue.series_id),
        ):
            queries.append(
                select(
                    Issue.id,
                    link.id,
                    link.identity_namespace,
                    link.external_id,
                    link.revision,
                    link.verification_state,
                )
                .join(link, field)
                .where(Issue.id.in_(group))
                .order_by(link.id)
            )
        for position, query in enumerate(queries):
            for row in await db.execute(query):
                if position == 0 or row[0] in proof:
                    proof.setdefault(row[0], []).append((position, tuple(row)))
        proofs.update((iid, fingerprint(values)) for iid, values in proof.items())
    return proofs


def stamp(proofs: dict[int, str], issue_ids: list[int]) -> str:
    if any(iid not in proofs for iid in issue_ids):
        raise ValidationError(_CHANGED)
    return fingerprint([(iid, proofs[iid]) for iid in sorted(issue_ids)])


async def require_current(db: AsyncSession, issue_ids: list[int], expected: str | None) -> None:
    if not expected or stamp(await bindings(db, issue_ids), issue_ids) != expected:
        raise ValidationError(_CHANGED)


async def remember(db: AsyncSession, receipt: dict[str, Any], issue_ids: list[int]) -> None:
    await db.flush()
    receipt["issues"] = issue_ids
    receipt["continuity"] = stamp(await bindings(db, issue_ids), issue_ids)


def _journal_stamp(row: Publication | LibraryConversion) -> str:
    return fingerprint(
        (
            row.id,
            row.operation_id,
            row.state,
            row.created_at,
            row.plan_json,
            (row.revision, row.active_file_id, row.active_path_key)
            if isinstance(row, Publication)
            else row.active,
        )
    )


async def history(db: AsyncSession, file_id: int) -> dict[str, dict[str, str]]:
    """Keep only proofs in the job. ON DELETE SET NULL detaches historical rows."""
    result: dict[str, dict[str, str]] = {}
    for model in _JOURNALS:
        entries = {}
        rows = await db.stream_scalars(
            select(model)
            .where(model.library_file_id == file_id)
            .execution_options(yield_per=16, populate_existing=True)
        )
        async for row in rows:
            if not isinstance(row, (Publication, LibraryConversion)):
                raise ValidationError(_CHANGED)
            busy = (
                (row.active_file_id or row.active_path_key)
                if isinstance(row, Publication)
                else row.active
            )
            if busy:
                raise ValidationError("This file has an active write. Finish recovery first.")
            entries[str(row.id)] = _journal_stamp(row)
        result[model.__tablename__] = entries
    return result


async def restore_history(db: AsyncSession, receipt: dict[str, Any]) -> None:
    """Only reconnect rows detached by this removal. Never rewrite plans or replay jobs."""
    for model in _JOURNALS:
        saved = receipt["history"][model.__tablename__]
        for batch in batched(map(int, saved), 200):
            rows = (
                await db.scalars(
                    select(model)
                    .where(model.id.in_(batch))
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).all()
            if len(rows) != len(batch):
                raise ValidationError(_CHANGED)
            for row in rows:
                if (
                    not isinstance(row, (Publication, LibraryConversion))
                    or row.library_file_id is not None
                    or _journal_stamp(row) != saved[str(row.id)]
                ):
                    raise ValidationError(_CHANGED)
                row.library_file_id = receipt["file_id"]
