"""Carry managed chapter evidence across a gap in library ownership."""

from __future__ import annotations

from itertools import batched
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.core.exceptions import ValidationError
from pullbox.models.library import LibraryFileStorageMode
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcPlacement,
    StoryArcPlacementOwnership,
    StoryArcPlacementState,
    StoryArcResolutionState,
)
from pullbox.models.story_arc_sync import StoryArcSyncWork, StoryArcSyncWorkState
from pullbox.services.story_arc_membership_policy import requires_order_review

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.library import LibraryFile
    from pullbox.services.library_disposal import VerifiedFile


def _eligible(row: StoryArcPlacement, member: IssueStoryArc, arc: StoryArc) -> bool:
    return (
        row.ownership is StoryArcPlacementOwnership.MANAGED
        and row.operation_token is None
        and row.creating_action_id is None
        and row.source_import_job_id is None
        and member.resolution_state is StoryArcResolutionState.RESOLVED
        and member.sync_eligible
        and not requires_order_review(member)
        and row.rendered_reading_order == member.sequence_number
        and arc.sync_enabled
    )


def _prior_path(row: StoryArcPlacement, file: VerifiedFile, arc: StoryArc) -> str | None:
    """An unprocessed reacquisition still has the first file's arc artifacts."""
    result = row.last_result or {}
    prior = result.get("canonical_change")
    if row.state is StoryArcPlacementState.CURRENT and result.get("status") == "complete":
        if prior is None:
            return str(file.path)
    elif (
        row.state is not StoryArcPlacementState.MISSING
        or result.get("error_code") != "library_source_removed"
    ):
        return None
    if (
        isinstance(prior, dict)
        and isinstance(prior.get("before"), str)
        and prior.get("after") == str(file.path)
        and prior.get("file_id") == row.library_file_id
        and prior.get("issue_id") == file.issue_id
        and prior.get("digest") == file.checksum
        and prior.get("revision") == arc.revision
        and not prior.get("restored_reference")
    ):
        return str(prior["before"])
    return None


async def detach_arc_sources(
    db: AsyncSession,
    file_ids: list[int],
    verified: dict[int, VerifiedFile],
    *,
    saved_checksum_only: bool = False,
) -> None:
    """Keep the arc artifact and chapter. Only a current, proven source may return."""
    for ids in batched(file_ids, 400):
        # Deleting a file cascades to its work. Lock even ready rows so a worker
        # cannot claim them after this check and start publishing during deletion.
        work = await db.scalars(
            select(StoryArcSyncWork)
            .where(StoryArcSyncWork.library_file_id.in_(ids))
            .order_by(StoryArcSyncWork.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        for item in work:
            if any(
                ident is not None
                for ident in (
                    item.origin_import_action_id,
                    item.origin_import_job_id,
                    item.origin_imported_story_arc_id,
                    item.origin_imported_story_arc_entry_id,
                )
            ):
                raise ValidationError(
                    "Story Arc work is retained for import rollback. Review the import history."
                )
            if item.state is StoryArcSyncWorkState.RUNNING or item.claim_token is not None:
                raise ValidationError("Story Arc file work is in progress. Retry deletion later.")
        rows = await db.execute(
            select(StoryArcPlacement, IssueStoryArc, StoryArc)
            .join(IssueStoryArc, IssueStoryArc.id == StoryArcPlacement.issue_story_arc_id)
            .join(StoryArc, StoryArc.id == IssueStoryArc.story_arc_id)
            .where(StoryArcPlacement.library_file_id.in_(ids))
            .order_by(StoryArcPlacement.id)
            .with_for_update(of=StoryArcPlacement)
            .execution_options(populate_existing=True)
        )
        for row, member, arc in rows:
            result = dict(row.last_result or {})
            if row.operation_token is not None or result.get("trash_receipt") is not None:
                raise ValidationError("Story Arc file work is in progress. Retry deletion later.")
            if row.creating_action_id is not None or row.source_import_job_id is not None:
                raise ValidationError(
                    "Story Arc file is retained for import rollback. Review the import history."
                )
            if row.library_file_id is None or row.state not in (
                StoryArcPlacementState.CURRENT,
                StoryArcPlacementState.MISSING,
            ):
                continue
            file = verified.get(row.library_file_id)
            before = _prior_path(row, file, arc) if file is not None else None
            result.pop("canonical_change", None)
            result.pop("detached_source", None)
            if (
                file is not None
                and before is not None
                and _eligible(row, member, arc)
                and file.issue_id == member.issue_id
                # Database Check can no longer stat a missing source. The prior
                # arc fingerprint and the returning bytes must both match.
                and (file.stamp is not None or saved_checksum_only)
                and file.checksum
                and (row.source_fingerprint or {}).get("sha256") == file.checksum
                and isinstance(result.get("target_fingerprint"), dict)
                and result.get("outcome") != "kept_after_review"
            ):
                result["detached_source"] = {
                    "before": before,
                    "digest": file.checksum,
                    "issue_id": member.issue_id,
                    "revision": arc.revision,
                }
            missing = {
                "schema_version": 1,
                "status": "missing",
                "error_code": "library_source_removed",
                "message": "Library file removed. The chapter was kept for reacquisition.",
            }
            row.state = StoryArcPlacementState.MISSING
            row.last_result = {**result, **missing}
            member.last_materialization_result = missing


async def reconnect_arc_sources(
    db: AsyncSession, file: LibraryFile, pairs: list[tuple[IssueStoryArc, StoryArc]]
) -> None:
    """Authorize ordinary placement preflight, never adopt or publish a file here."""
    if not pairs or not file.file_hash or file.storage_mode is not LibraryFileStorageMode.MANAGED:
        return
    by_id = {m.id: (m, a) for m, a in pairs}
    rows = await db.scalars(
        select(StoryArcPlacement)
        .where(
            StoryArcPlacement.issue_story_arc_id.in_(by_id),
            StoryArcPlacement.library_file_id.is_(None),
            StoryArcPlacement.state == StoryArcPlacementState.MISSING,
        )
        .with_for_update()
    )
    for row in rows:
        member, arc = by_id[row.issue_story_arc_id]
        result = dict(row.last_result or {})
        detached = result.pop("detached_source", None)
        if (
            not isinstance(detached, dict)
            or not _eligible(row, member, arc)
            or result.get("error_code") != "library_source_removed"
            or not isinstance(detached.get("before"), str)
            or detached.get("revision") != arc.revision
            or detached.get("issue_id") != member.issue_id
            or member.issue_id != file.issue_id
            or detached.get("digest") != file.file_hash
            or (row.source_fingerprint or {}).get("sha256") != file.file_hash
        ):
            continue
        row.library_file_id = file.id
        result["canonical_change"] = {**detached, "after": file.file_path, "file_id": file.id}
        row.last_result = result
