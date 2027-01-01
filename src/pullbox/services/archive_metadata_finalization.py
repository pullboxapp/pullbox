"""Finalize proven paired publication in the caller's database transaction."""

from datetime import UTC, datetime

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.operation_logging import committed_event
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.archive_metadata_publication import PublicationState
from pullbox.schemas.issue_characters import CharacterAssignments
from pullbox.schemas.issue_subjects import SubjectAssignments
from pullbox.schemas.metadata_credits import CreatorAssignments
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.services import issue_character_editor, issue_credit_editor, issue_subject_editor
from pullbox.services.archive_metadata_binding import (
    ArchiveMetadataBinding,
    revalidate_archive_metadata_target,
)
from pullbox.services.archive_metadata_publication import (
    ArchivePublicationError,
    ArchivePublicationInspection,
    ArchivePublicationReceipt,
    _clean_session,
    _directories_unchanged,
    _file_work,
    _lock_binding,
    _locked_row,
    _published,
    _receipt,
    _stat_fingerprint,
    load_archive_publication,
)
from pullbox.services.archive_series_metadata import project_archive_series
from pullbox.services.file_variants import follow_verified_conversion, placement
from pullbox.services.import_archive_publication import (
    acknowledge_import_archive_publication,
    require_import_archive_owner,
)
from pullbox.services.import_file_edit_history import record_post_import_edit
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_entity_values import (
    apply_issue_metadata_values,
    apply_series_metadata_values,
)
from pullbox.services.metadata_writer_identity import metadata_write_scope


async def apply_bound_archive_metadata(
    session: AsyncSession,
    binding: ArchiveMetadataBinding,
    series_snapshot: MetadataSnapshot,
    issue_snapshot: MetadataSnapshot,
    *,
    issue_only: bool = False,
    creator_assignments: CreatorAssignments | None = None,
    character_assignments: CharacterAssignments | None = None,
    subject_assignments: dict[str, SubjectAssignments] | None = None,
) -> None:
    """Apply a proven publication's descriptive values without changing identities/counts."""
    bound = binding.metadata
    series_snapshot = project_archive_series(series_snapshot, bound.series.values)
    if binding.publication_format and not issue_only:
        # XML Format is per copy. Do not promote it, or its origin, to this series.
        fields = {"series_type", "archive_format"}
        previous = bound.series.baseline
        retained = tuple(o for o in previous.origins if o.field in fields) if previous else ()
        series_snapshot = series_snapshot.model_copy(
            update={
                "values": series_snapshot.values.model_copy(
                    update={key: getattr(bound.series.values, key) for key in fields}
                ),
                "origins": tuple(o for o in series_snapshot.origins if o.field not in fields)
                + retained,
            }
        )
    if (
        not series_snapshot.values.title
        or not series_snapshot.values.sort_title
        or series_snapshot.values.issue_count != bound.series.values.issue_count
        or issue_snapshot.values.issue_number_text != bound.issues[0].values.issue_number_text
    ):
        raise ArchivePublicationError("invalid_plan")
    entities = [(bound.issues[0], issue_snapshot)]
    async with metadata_write_scope(session):
        if not issue_only:
            entities.insert(0, (bound.series, series_snapshot))
            series = await session.get(Series, bound.series.local_id)
            assert series is not None
            await apply_series_metadata_values(
                session, series, series_snapshot.values, before=bound.series.values
            )
        issue = await session.get(Issue, bound.issues[0].local_id)
        assert issue is not None
        changes = {}
        if character_assignments:
            changes = await issue_character_editor.validate(
                session, issue.id, issue_snapshot.values.characters or (), character_assignments
            )
        subjects = await issue_subject_editor.validate(
            session,
            bound,
            {k: getattr(issue_snapshot.values, k) for k in subject_assignments or {}},
            subject_assignments or {},
        )
        apply_issue_metadata_values(issue, issue_snapshot.values)
        await issue_credit_editor.save(
            session, issue.id, issue_snapshot.values.credits, creator_assignments
        )
        await save_metadata_baselines(
            session,
            [
                MetadataBaselineWrite(entity.local_id, snapshot, entity.baseline_revision)
                for entity, snapshot in entities
                if entity.baseline != snapshot
            ],
            workflow="synchronize",
        )
        await issue_character_editor.save(session, issue.id, changes)
        await issue_subject_editor.save(session, issue.id, subjects)


def _check_output(
    receipt: ArchivePublicationReceipt, inspection: ArchivePublicationInspection
) -> datetime:
    try:
        _directories_unchanged(receipt.plan)
        info = receipt.plan.target.path.lstat()
        if _stat_fingerprint(info) != inspection.fingerprint or not _published(
            receipt.plan, inspection
        ):
            raise ArchivePublicationError("inspection_changed")
        # Match existing registration/binding conversion, not ns-to-float division
        # which can round a submicrosecond boundary differently from stat.st_mtime.
        return datetime.fromtimestamp(info.st_mtime, UTC)
    except OSError:
        raise ArchivePublicationError("inspection_changed") from None


async def finalize_archive_publication(
    session: AsyncSession,
    receipt: ArchivePublicationReceipt,
    inspection: ArchivePublicationInspection,
) -> ArchivePublicationReceipt:
    """Adopt only an independently inspected, still-current publication.

    Hashing belongs to inspection outside this transaction. Short file rechecks
    are offloaded under the journal lock. A completed replay is historical proof,
    not permission to reapply metadata or proof of current filesystem ownership.
    Workflow rollback journals and legacy writers still need owner integration.
    """
    _clean_session(session)
    if (inspection.operation_id, inspection.revision) != (receipt.operation_id, receipt.revision):
        raise ArchivePublicationError("publication_changed")
    async with metadata_write_scope(session):
        known = await load_archive_publication(session, receipt.operation_id)
        if known is None:
            raise ArchivePublicationError("publication_missing")
        if known.plan != receipt.plan:
            raise ArchivePublicationError("publication_changed")
        await _lock_binding(session, known.plan)
        row = await _locked_row(session, receipt.operation_id)
        current = _receipt(row)
        if current.state is PublicationState.FINALIZED and (
            current == receipt
            or (
                receipt.state is PublicationState.PUBLISHED
                and current.revision == receipt.revision + 1
                and current.plan == receipt.plan
            )
        ):
            return current
        if current != receipt:
            raise ArchivePublicationError("publication_changed")
        if current.state is not PublicationState.PUBLISHED:
            raise ArchivePublicationError("publication_not_published")
        plan = receipt.plan
        await require_import_archive_owner(session, plan)
        await revalidate_archive_metadata_target(session, plan.target)
        modified_at = await _file_work(lambda stop: _check_output(receipt, inspection))
        if plan.unlink is not None:
            from pullbox.services.issue_unlink_library import apply_unlink

            await apply_unlink(session, plan.target.binding.metadata, plan.unlink, plan.issue)
        elif (
            plan.propagation_fields is None and not plan.identity_only and not plan.projection_only
        ):
            await apply_bound_archive_metadata(
                session,
                plan.target.binding,
                plan.series,
                plan.issue,
                issue_only=plan.issue_only,
                creator_assignments=plan.creator_assignments,
                character_assignments=plan.character_assignments,
                subject_assignments=plan.subject_assignments,
            )
        assert inspection.fingerprint is not None
        await record_verified_archive_file(session, receipt, modified_at)
        await acknowledge_import_archive_publication(session, receipt)
        await session.flush()
        await _file_work(lambda stop: _check_output(receipt, inspection))
        row.state = PublicationState.FINALIZED
        row.revision += 1
        row.active_file_id = None
        row.active_path_key = None
        await session.flush()
        binding = plan.target.binding
        committed_event(
            session,
            structlog.get_logger(__name__),
            "metadata_archive_finalized",
            outcome="completed",
            destination="comic_file",
            library_file_id=binding.library_file_id,
            issue_id=binding.metadata.issues[0].local_id,
            series_id=binding.metadata.series.local_id,
            checksum_verified=True,
            publication_id=str(receipt.operation_id),
            recovery_state=row.state.value,
            revision=row.revision,
        )
        return _receipt(row)


async def record_verified_archive_file(
    session: AsyncSession, receipt: ArchivePublicationReceipt, modified_at: datetime
) -> None:
    """Record an exact published output without replaying its descriptive metadata."""
    plan = receipt.plan
    file = await session.get(LibraryFile, plan.target.binding.library_file_id)
    if file is None:
        raise ArchivePublicationError("publication_changed")
    from pullbox.services.metadata_sync_exemption import record_exemption

    record_exemption(file, plan)
    if "initial_projection" in (file.naming_snapshot or {}):
        snapshot = dict(file.naming_snapshot)
        del snapshot["initial_projection"]
        file.naming_snapshot = snapshot
    # Legacy placements depend on the archive bytes. A different pre-write
    # checksum may indicate a replacement, not the file the user identified.
    previous = (
        placement(file)
        if not file.source_signature and file.file_hash == plan.source_digest
        else None
    )
    file.file_size = plan.stage_fingerprint[2]
    file.page_count = plan.file_page_count
    file.file_modified_at = modified_at
    file.file_hash = plan.output_digest
    if previous is not None:
        await follow_verified_conversion(session, file, previous)
    file.has_comicinfo = True
    if (
        not plan.identity_only
        and plan.unlink is None
        and plan.propagation_fields is None
        and "download_metadata_preserved" in (file.naming_snapshot or {})
    ):
        # A complete pair was verified; a partial series-field edit is not that proof.
        snapshot = dict(file.naming_snapshot)
        del snapshot["download_metadata_preserved"]
        file.naming_snapshot = snapshot
    if plan.import_owner is None:
        await record_post_import_edit(
            session, file.id, kind="metadata", operation_id=receipt.operation_id
        )
