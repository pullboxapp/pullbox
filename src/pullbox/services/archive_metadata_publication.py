"""Durable intent and serialized publication; canonical finalization stays separate."""

import asyncio
import hashlib
import os
import stat
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event
from typing import Literal
from uuid import UUID

import structlog
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.archive_metadata import read_archive_metadata
from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.core.operation_logging import trace_fields
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication, PublicationState
from pullbox.schemas.archive_publication_owner import ImportArchiveOwner
from pullbox.schemas.issue_characters import CharacterAssignments
from pullbox.schemas.issue_metadata_editor import IdentityWrite
from pullbox.schemas.issue_subjects import SubjectAssignments
from pullbox.schemas.issue_unlink import UnlinkIntent
from pullbox.schemas.metadata_credits import CreatorAssignments
from pullbox.schemas.metadata_issue_arcs import ArcProjection
from pullbox.schemas.metadata_labels import MANAGED_LIST_FIELDS, GenreProjection
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.services.archive_metadata_binding import (
    ArchiveMetadataTarget,
    FileFingerprint,
    lock_archive_metadata_binding,
    revalidate_archive_metadata_target,
)
from pullbox.services.archive_metadata_rendering import (
    ArchiveMetadataRenderError,
    render_archive_metadata,
)
from pullbox.services.archive_series_metadata import project_archive_series
from pullbox.services.library_mutation_coordination import lock_file_mutation_admission
from pullbox.services.metadata_credits import check_archive_credits
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.utilities.executors.archive_metadata_staging import StagedArchiveMetadata

_MAX_PLAN_BYTES = 4 * 1024 * 1024


class ArchivePublicationError(ValueError):
    """Fixed publication diagnostic without paths or embedded payloads."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class ArchivePublicationPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    target: ArchiveMetadataTarget
    stage_path: Path
    stage_fingerprint: FileFingerprint
    source_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    output_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    series: MetadataSnapshot
    issue: MetadataSnapshot
    import_owner: ImportArchiveOwner | None = None
    metadata_job_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    remember_sync_size_limit: int | None = Field(
        default=None, gt=0, strict=True, exclude_if=lambda v: v is None
    )
    include_rescan: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    projection_only: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)
    issue_only: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)
    creator_assignments: CreatorAssignments | None = Field(default=None, exclude_if=lambda v: not v)
    subject_assignments: dict[str, SubjectAssignments] = Field(
        default_factory=dict, exclude_if=lambda v: not v
    )
    character_assignments: CharacterAssignments | None = Field(
        default=None, exclude_if=lambda v: not v
    )
    issue_roster_updates: frozenset[str] = Field(default=frozenset(), exclude_if=lambda v: not v)
    identity_only: IdentityWrite = Field(default=False, exclude_if=lambda value: not value)
    unlink: UnlinkIntent | None = Field(default=None, exclude_if=lambda v: v is None)
    propagation_fields: frozenset[str] | None = None
    genre_projection: GenreProjection | None = Field(default=None, exclude_if=lambda v: v is None)
    arc_projection: ArcProjection | None = Field(default=None, exclude_if=lambda v: v is None)
    previous_catalog_count: int | None = Field(default=None, gt=0, exclude_if=lambda v: v is None)
    registered_count: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    file_page_count: int | None = Field(
        default=None, gt=0, strict=True, exclude_if=lambda v: v is None
    )
    legacy_artist_projection: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    binding_proof: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$", exclude_if=lambda v: v is None
    )
    legacy_series_title: str | None = Field(
        default=None, min_length=1, max_length=500, exclude_if=lambda v: v is None
    )

    @model_validator(mode="after")
    def validate_projection(self) -> "ArchivePublicationPlan":
        if self.projection_only and (
            not self.metadata_job_id
            or self.import_owner
            or self.unlink
            or self.identity_only
            or self.propagation_fields is not None
            or self.issue_only
            or self.remember_sync_size_limit
        ):
            raise ValueError("Invalid library synchronization scope")
        if self.subject_assignments and (
            not self.issue_only
            or self.import_owner
            or self.identity_only
            or self.unlink
            or self.propagation_fields is not None
            or any(
                k not in ("teams", "locations", "universes") or not getattr(self.issue.values, k)
                for k in self.subject_assignments
            )
        ):
            raise ValueError("Invalid issue appearance assignments")
        if self.character_assignments is not None and (
            not self.issue_only
            or self.import_owner
            or self.identity_only
            or self.unlink
            or self.propagation_fields is not None
            or not self.issue.values.characters
        ):
            raise ValueError("Invalid issue character assignments")
        if self.creator_assignments is not None and (
            not self.issue_only
            or self.import_owner
            or self.identity_only
            or self.unlink
            or self.propagation_fields is not None
            or not self.issue.values.credits
        ):
            raise ValueError("Invalid issue creator assignments")
        if self.include_rescan and self.remember_sync_size_limit is None:
            raise ValueError("Rescan requires a persistent file size approval")
        if self.remember_sync_size_limit is not None and (
            not self.metadata_job_id or self.import_owner or self.unlink or self.identity_only
        ):
            raise ValueError("Invalid metadata sync size approval")
        if self.issue_roster_updates and (
            not self.issue_only
            or self.import_owner
            or self.identity_only
            or self.unlink
            or self.propagation_fields is not None
            or not self.issue_roster_updates.issubset(MANAGED_LIST_FIELDS)
        ):
            raise ValueError("Invalid provider roster update")
        if self.unlink is not None:
            prior = self.target.binding.metadata.issues[0].identities
            if (
                not self.issue_only
                or self.import_owner
                or self.metadata_job_id
                or self.identity_only
                or self.propagation_fields is not None
                or self.previous_catalog_count
                or self.legacy_artist_projection
                or self.legacy_series_title
                or not set(self.unlink.removed) <= set(prior)
                or tuple(r for r in prior if r not in self.unlink.removed) != self.issue.identities
            ):
                raise ValueError("Invalid issue unlink plan")
        if self.identity_only and (
            self.import_owner
            or self.propagation_fields is not None
            or self.previous_catalog_count
            or self.legacy_artist_projection
            or self.legacy_series_title
        ):
            raise ValueError("An ID correction cannot include other metadata changes")
        if self.legacy_series_title is not None:
            from pullbox.services.archive_metadata_rendering import (
                import_title_label,
                series_title_variant,
            )

            if (
                self.import_owner is not None
                or self.propagation_fields is not None
                or not self.series.values.title
                or self.series.values.title != self.target.binding.metadata.series.values.title
                or not (
                    series_title_variant(self.legacy_series_title, self.series.values.title)
                    or import_title_label(
                        self.legacy_series_title,
                        self.series.values.title,
                        self.target.binding.metadata.series.values.publisher,
                        self.target.binding.metadata.series.values.series_type,
                    )
                )
            ):
                raise ValueError("Invalid legacy series title")
        if self.legacy_artist_projection and (
            self.import_owner is not None
            or len(self.target.binding.metadata.issues) != 1
            or not self.issue.values.credits
            or self.issue.values.credits != self.target.binding.metadata.issues[0].values.credits
        ):
            raise ValueError("Invalid legacy artist projection")
        if self.registered_count and (
            not self.previous_catalog_count
            or not self.series.values.issue_count
            or self.previous_catalog_count >= self.series.values.issue_count
        ):
            raise ValueError("Invalid registered catalog growth")
        if self.previous_catalog_count is not None and (
            not self.series.values.issue_count
            or self.previous_catalog_count == self.series.values.issue_count
            or self.series.values.issue_count
            != self.target.binding.metadata.series.values.issue_count
            or self.import_owner is not None
        ):
            raise ValueError("Invalid catalog count correction")
        if self.propagation_fields is not None:
            from pullbox.services.series_metadata_propagation_preview import canonical_snapshot
            from pullbox.services.series_metadata_propagation_rendering import (
                FIELDS,
                INTERNAL_FIELDS,
                REPLACEMENTS,
            )

            bound = self.target.binding.metadata
            selected = self.propagation_fields - INTERNAL_FIELDS
            if (
                not selected
                or not selected <= FIELDS.keys()
                or any(
                    marker in self.propagation_fields and key not in self.propagation_fields
                    for key, marker in REPLACEMENTS.items()
                )
                or ("issue_count" in self.propagation_fields)
                != (self.previous_catalog_count is not None)
                or self.import_owner is not None
                or self.series != canonical_snapshot(bound.series, MetadataEntityKind.SERIES)
                or self.issue != canonical_snapshot(bound.issues[0], MetadataEntityKind.ISSUE)
            ):
                raise ValueError("Invalid selected-field propagation plan")
        return self


@dataclass(frozen=True)
class ArchivePublicationReceipt:
    operation_id: UUID
    revision: int
    state: PublicationState
    plan: ArchivePublicationPlan


@dataclass(frozen=True)
class ArchivePublicationInspection:
    operation_id: UUID
    revision: int
    fingerprint: FileFingerprint | None
    digest: str | None


def _fingerprint(path: Path) -> FileFingerprint | None:
    try:
        return _stat_fingerprint(path.lstat())
    except FileNotFoundError:
        return None


def _stat_fingerprint(info: os.stat_result) -> FileFingerprint:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_mode,
    )


def _check_cancelled(stop: Event) -> None:
    if stop.is_set():
        raise ArchivePublicationError("cancelled")


async def _file_work[T](work: Callable[[Event], T]) -> T:
    stop = Event()
    task = asyncio.create_task(asyncio.to_thread(work, stop))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        stop.set()
        while not task.done():
            with suppress(asyncio.CancelledError, OSError, ValueError):
                await asyncio.shield(task)
        if not task.cancelled():
            task.exception()
        raise


def _digest(path: Path, expected: FileFingerprint, stop: Event) -> str:
    _check_cancelled(stop)
    if not stat.S_ISREG(expected[5]):
        raise ArchivePublicationError("file_changed")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        if _stat_fingerprint(os.fstat(stream.fileno())) != expected:
            raise ArchivePublicationError("file_changed")
        digest = hashlib.sha256()
        remaining = expected[2]
        while remaining:
            _check_cancelled(stop)
            chunk = stream.read(min(1024 * 1024, remaining))
            if not chunk:
                raise ArchivePublicationError("file_changed")
            remaining -= len(chunk)
            digest.update(chunk)
        if (
            stream.read(1)
            or _stat_fingerprint(os.fstat(stream.fileno())) != expected
            or _fingerprint(path) != expected
        ):
            raise ArchivePublicationError("file_changed")
    return digest.hexdigest()


async def verified_source_digest(target: ArchiveMetadataTarget) -> str:
    """Verify the actual bytes, not just a catalog hash or a matching timestamp."""
    return await _file_work(lambda stop: _digest(target.path, target.fingerprint, stop))


async def prepare_archive_publication(
    target: ArchiveMetadataTarget,
    staged: StagedArchiveMetadata,
    series: MetadataSnapshot,
    issue: MetadataSnapshot,
    *,
    propagation_fields: frozenset[str] | None = None,
    previous_catalog_count: int | None = None,
    legacy_artist_projection: bool = False,
    identity_only: IdentityWrite = False,
    preserve_genre_variants: bool = False,
    preserve_hidden_fields: bool = False,
    unlink: UnlinkIntent | None = None,
    genre_projection: GenreProjection | None = None,
    arc_projection: ArcProjection | None = None,
    preserved_summaries: tuple[str | None, str | None] | None = None,
) -> ArchivePublicationPlan:
    """Hash verified evidence outside DB sessions; change only the private stage mode."""
    return await _file_work(
        lambda stop: _prepare(
            target,
            staged,
            series,
            issue,
            stop,
            propagation_fields,
            previous_catalog_count,
            legacy_artist_projection,
            identity_only,
            preserve_genre_variants,
            preserve_hidden_fields,
            unlink,
            genre_projection,
            arc_projection,
            preserved_summaries,
        )
    )


def _prepare(
    target: ArchiveMetadataTarget,
    staged: StagedArchiveMetadata,
    series: MetadataSnapshot,
    issue: MetadataSnapshot,
    stop: Event,
    propagation_fields: frozenset[str] | None = None,
    previous_catalog_count: int | None = None,
    legacy_artist_projection: bool = False,
    identity_only: IdentityWrite = False,
    preserve_genre_variants: bool = False,
    preserve_hidden_fields: bool = False,
    unlink: UnlinkIntent | None = None,
    genre_projection: GenreProjection | None = None,
    arc_projection: ArcProjection | None = None,
    preserved_summaries: tuple[str | None, str | None] | None = None,
) -> ArchivePublicationPlan:
    _check_cancelled(stop)
    bound = target.binding.metadata
    series = project_archive_series(series, bound.series.values)
    if (
        series.entity_kind is not MetadataEntityKind.SERIES
        or issue.entity_kind is not MetadataEntityKind.ISSUE
        or series.identities != bound.series.identities
        or (unlink is None and issue.identities != bound.issues[0].identities)
        or staged.source_path != target.path
        or staged.source_fingerprint != target.fingerprint
        or staged.path.parent.parent != target.path.parent
        or not staged.path.parent.name.startswith(".pullbox-metadata-stage-")
        or staged.path.name != "metadata.cbz"
        or staged.path.resolve(strict=True) != staged.path
        or staged.output_fingerprint[0] != target.fingerprint[0]
    ):
        raise _plan_rejected(target, "invalid_plan", "stage_binding")
    target.check_unchanged()
    staged.check_unchanged()
    files = read_archive_metadata(
        staged.path, "cbz", max_solid_scan_bytes=_MAX_PLAN_BYTES, inspect_pages=True
    )
    if legacy_artist_projection:
        files = replace(files, legacy_artist_projection=True)
    if target.binding.verified_collection:
        files = replace(files, verified_collection=True)
    try:
        if unlink is not None:
            from pullbox.services.issue_unlink_xml import unlink_pair
            from pullbox.services.series_metadata_propagation_preview import canonical_snapshot

            original = read_archive_metadata(
                target.path, "cbz", max_solid_scan_bytes=_MAX_PLAN_BYTES, inspect_pages=True
            )
            pair = unlink_pair(
                series,
                canonical_snapshot(bound.issues[0], MetadataEntityKind.ISSUE),
                issue,
                original,
                unlink.series_after,
            )
        elif identity_only:
            original = read_archive_metadata(
                target.path, "cbz", max_solid_scan_bytes=_MAX_PLAN_BYTES
            )
            pair = render_archive_metadata(series, issue, original, identity_only=identity_only)
        else:
            pair = render_archive_metadata(
                series,
                issue,
                files,
                propagation_fields=propagation_fields,
                genre_projection=genre_projection,
                arc_projection=arc_projection,
                preserve_genre_variants=preserve_genre_variants,
                preserved_summaries=preserved_summaries,
                preserve_hidden_fields=preserve_hidden_fields,
            )
        if pair.comicinfo != files.comicinfo.payload or pair.metroninfo != files.metroninfo.payload:
            raise ArchivePublicationError("snapshot_disagrees")
        if propagation_fields is not None:
            original = read_archive_metadata(
                target.path, "cbz", max_solid_scan_bytes=_MAX_PLAN_BYTES, inspect_pages=True
            )
            if legacy_artist_projection:
                original = replace(original, legacy_artist_projection=True)
            if target.binding.verified_collection:
                original = replace(original, verified_collection=True)
            expected = render_archive_metadata(
                series,
                issue,
                original,
                propagation_fields=propagation_fields,
                genre_projection=genre_projection,
                arc_projection=arc_projection,
            )
            if expected != pair:
                raise ArchivePublicationError("snapshot_disagrees")
    except ArchiveMetadataRenderError:
        raise ArchivePublicationError("snapshot_disagrees") from None
    _check_cancelled(stop)
    fd = os.open(staged.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        if _stat_fingerprint(os.fstat(stream.fileno())) != staged.output_fingerprint:
            raise ArchivePublicationError("file_changed")
        os.fchmod(stream.fileno(), stat.S_IMODE(target.fingerprint[5]) & 0o777)
        output = _stat_fingerprint(os.fstat(stream.fileno()))
        os.fsync(stream.fileno())
    plan = ArchivePublicationPlan(
        target=target,
        stage_path=staged.path,
        stage_fingerprint=output,
        source_digest=_digest(target.path, target.fingerprint, stop),
        output_digest=_digest(staged.path, output, stop),
        file_page_count=files.file_page_count,
        series=series,
        issue=issue,
        propagation_fields=propagation_fields,
        genre_projection=genre_projection,
        arc_projection=arc_projection,
        previous_catalog_count=previous_catalog_count,
        legacy_artist_projection=legacy_artist_projection,
        identity_only=identity_only,
        issue_only=unlink is not None,
        unlink=unlink,
    )
    _encode(plan)
    return plan


def _plan_rejected(
    target: ArchiveMetadataTarget, code: str, reason: str
) -> ArchivePublicationError:
    binding = target.binding
    structlog.get_logger(__name__).warning(
        "metadata_archive_plan_rejected",
        **trace_fields(),
        outcome="failed",
        phase="prepare",
        destination="comic_file",
        series_id=binding.metadata.series.local_id,
        issue_id=binding.metadata.issues[0].local_id,
        library_file_id=binding.library_file_id,
        error_code=code,
        reason_code=reason,
    )
    return ArchivePublicationError(code)


def _encode(plan: ArchivePublicationPlan) -> str:
    encoded = plan.model_dump_json()
    if len(encoded.encode("utf-8")) > _MAX_PLAN_BYTES:
        raise _plan_rejected(plan.target, "plan_too_large", "plan_size")
    restored = ArchivePublicationPlan.model_validate_json(encoded)
    if restored != plan:
        policies_changed = (
            restored.target.binding.metadata.policies != plan.target.binding.metadata.policies
        )
        raise _plan_rejected(
            plan.target,
            "invalid_plan",
            "source_policy_roundtrip" if policies_changed else "plan_roundtrip",
        )
    return encoded


def _receipt(row: ArchiveMetadataPublication) -> ArchivePublicationReceipt:
    try:
        if len(row.plan_json.encode("utf-8")) > _MAX_PLAN_BYTES:
            raise ValueError("Too large")
        plan = ArchivePublicationPlan.model_validate_json(row.plan_json)
        return ArchivePublicationReceipt(UUID(row.operation_id), row.revision, row.state, plan)
    except ValueError:
        raise ArchivePublicationError("invalid_journal") from None


def _clean_session(session: AsyncSession) -> None:
    if session.new or session.dirty or session.deleted:
        raise ArchivePublicationError("pending_session_changes")


async def load_archive_publication(
    session: AsyncSession, operation_id: UUID
) -> ArchivePublicationReceipt | None:
    _clean_session(session)
    row = await session.scalar(
        select(ArchiveMetadataPublication)
        .where(ArchiveMetadataPublication.operation_id == str(operation_id))
        .execution_options(populate_existing=True)
    )
    return _receipt(row) if row else None


async def _verify_projection_digest(session: AsyncSession, plan: ArchivePublicationPlan) -> None:
    if plan.projection_only:
        from pullbox.models import LibraryFile
        from pullbox.services.rescan_checksums import current_digest

        file = await session.get(LibraryFile, plan.target.binding.library_file_id)
        if file is None or await current_digest(session, file) != plan.source_digest:
            raise ArchivePublicationError("approval_changed")


async def _lock_binding(session: AsyncSession, plan: ArchivePublicationPlan) -> None:
    from pullbox.services.import_archive_publication import lock_import_archive_owner
    from pullbox.services.import_file_edit_history import lock_import_file_history

    await lock_import_archive_owner(session, plan.import_owner)
    if plan.import_owner is None:
        await lock_import_file_history(session, plan.target.binding.library_file_id)
    await lock_archive_metadata_binding(session, plan.target.binding)


async def record_archive_publication(
    session: AsyncSession, plan: ArchivePublicationPlan, operation_id: UUID
) -> ArchivePublicationReceipt:
    """Caller must commit this intent before any filesystem publication.

    Reservations do not expire. Recovery needs the same row lock as publication;
    elapsed time is never permission to let another writer take over.
    """
    from pullbox.services.import_archive_publication import require_import_archive_owner
    from pullbox.services.library_conversion_recovery import require_no_library_conversion
    from pullbox.services.library_removal import require_no_library_removal

    _clean_session(session)
    encoded = _encode(plan)
    path_key = hashlib.sha256(os.fsencode(plan.target.path)).hexdigest()
    try:
        async with metadata_write_scope(session):
            await lock_file_mutation_admission(session)
            await require_no_library_removal(
                session, plan.target.path, plan.stage_path, include_descendants=False
            )
            await require_no_library_conversion(
                session, plan.target.path, plan.stage_path, include_descendants=False
            )
            await _lock_binding(session, plan)
            existing = await load_archive_publication(session, operation_id)
            if existing:
                if existing.plan != plan:
                    raise ArchivePublicationError("operation_reused")
                return existing
            busy = await session.scalar(
                select(ArchiveMetadataPublication.id)
                .where(
                    or_(
                        ArchiveMetadataPublication.active_file_id
                        == plan.target.binding.library_file_id,
                        ArchiveMetadataPublication.active_path_key == path_key,
                    )
                )
                .limit(1)
            )
            if busy:
                raise ArchivePublicationError("publication_busy")
            await require_import_archive_owner(session, plan)
            await revalidate_archive_metadata_target(session, plan.target)
            await _verify_projection_digest(session, plan)
            row = ArchiveMetadataPublication(
                operation_id=str(operation_id),
                library_file_id=plan.target.binding.library_file_id,
                active_file_id=plan.target.binding.library_file_id,
                active_path_key=path_key,
                plan_json=encoded,
            )
            session.add(row)
            await session.flush()
            session.info[f"archive_intent:{operation_id}"] = session.sync_session.get_transaction()
            return _receipt(row)
    except IntegrityError:
        raise ArchivePublicationError("publication_busy") from None


async def _locked_row(session: AsyncSession, operation_id: UUID) -> ArchiveMetadataPublication:
    row = await session.scalar(
        select(ArchiveMetadataPublication)
        .where(ArchiveMetadataPublication.operation_id == str(operation_id))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise ArchivePublicationError("publication_missing")
    return row


def _directories_unchanged(plan: ArchivePublicationPlan) -> None:
    for path, device, inode, mode in plan.target.directories:
        info = path.lstat()
        if (info.st_dev, info.st_ino, info.st_mode) != (device, inode, mode):
            raise ArchivePublicationError("directories_changed")


async def publish_archive_publication(
    session: AsyncSession, operation_id: UUID
) -> ArchivePublicationReceipt:
    """Replace under a short DB write lock, using an already committed intent.

    Only stat/rename/directory-sync operations occur in the short offloaded file
    boundary, never archive reads or hashes. Cancellation joins it before releasing
    the DB lock. Commit failure leaves intent for evidence-based recovery. The
    reservation remains until separate canonical DB finalization commits. Existing
    writers still require workflow ownership and rollback integration.
    """
    from pullbox.services.import_archive_publication import require_import_archive_owner

    _clean_session(session)
    if (
        session.info.get(f"archive_intent:{operation_id}") is session.sync_session.get_transaction()
        and session.in_transaction()
    ):
        raise ArchivePublicationError("intent_not_committed")
    async with metadata_write_scope(session):
        receipt = await load_archive_publication(session, operation_id)
        if receipt is None:
            raise ArchivePublicationError("publication_missing")
        await _lock_binding(session, receipt.plan)
        row = await _locked_row(session, operation_id)
        if row.state is not PublicationState.INTENDED:
            raise ArchivePublicationError("publication_not_intended")
        plan = _receipt(row).plan
        await require_import_archive_owner(session, plan)
        if plan.import_owner is None:
            from pullbox.services.archive_metadata_binding import require_unowned_metadata_file

            await require_unowned_metadata_file(session, plan.target.binding.library_file_id)
        await revalidate_archive_metadata_target(session, plan.target)
        await _verify_projection_digest(session, plan)
        if plan.binding_proof:
            from pullbox.services.registered_binding import still_verified

            bound = plan.target.binding
            if not await still_verified(
                session,
                bound.library_file_id,
                bound.metadata.issues[0].local_id,
                plan.source_digest,
                plan.binding_proof,
            ):
                raise ArchivePublicationError("approval_changed")
        if plan.unlink is not None:
            from pullbox.services.issue_unlink_library import project_unlink

            approved = await project_unlink(
                session,
                plan.target.binding.metadata,
                next(iter(plan.unlink.removed), None),
                plan.unlink.actor_id,
                plan.unlink.series_after,
            )
            if approved != (plan.unlink, plan.issue):
                raise ArchivePublicationError("approval_changed")
        elif plan.propagation_fields is None and not plan.identity_only:
            member = plan.target.binding.metadata.issues[0]
            await check_archive_credits(
                session, member.local_id, member.values.credits, plan.issue.values.credits
            )
        if plan.legacy_series_title is not None:
            from pullbox.services.legacy_import_count import legacy_import_digest

            if (
                await legacy_import_digest(
                    session, plan.target, original_title=plan.legacy_series_title
                )
                != plan.source_digest
            ):
                raise ArchivePublicationError("approval_changed")
        if plan.previous_catalog_count is not None:
            from pullbox.services.catalog_count_sync import require_count_proof

            await require_count_proof(
                session,
                plan.target,
                plan.previous_catalog_count,
                plan.source_digest,
                registered=plan.registered_count,
                pending_id=row.id,
            )
        if plan.genre_projection:
            from pullbox.services.genre_inheritance import require_genre_proof

            await require_genre_proof(session, plan)
        if plan.arc_projection:
            from pullbox.services.arc_inheritance import require_arc_proof

            await require_arc_proof(session, plan)
        updates = plan.issue_roster_updates
        if plan.propagation_fields:
            from pullbox.services.series_metadata_propagation_rendering import REPLACEMENTS

            updates = frozenset(
                key for key, marker in REPLACEMENTS.items() if marker in plan.propagation_fields
            )
        if updates:
            from pullbox.services.managed_appearance_sync import require_replacements

            await require_replacements(session, plan, updates)
        if plan.legacy_artist_projection:
            from pullbox.services.legacy_credit_sync import artist_projection_digest

            if await artist_projection_digest(session, plan.target) != plan.source_digest:
                raise ArchivePublicationError("approval_changed")
        await _file_work(lambda stop: _publish_files(plan, stop))
        row.state = PublicationState.PUBLISHED
        row.revision += 1
        await session.flush()
        return _receipt(row)


def _publish_files(plan: ArchivePublicationPlan, stop: Event) -> None:
    plan.target.check_unchanged()
    if (
        plan.stage_path.resolve(strict=True) != plan.stage_path
        or _fingerprint(plan.stage_path) != plan.stage_fingerprint
    ):
        raise ArchivePublicationError("file_changed")
    _check_cancelled(stop)
    os.replace(plan.stage_path, plan.target.path)
    # Persist the destination directory entry before reporting publication. A
    # failed sync leaves intent for inspection, never permission to publish again.
    fd = os.open(plan.target.path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


async def inspect_archive_publication(
    receipt: ArchivePublicationReceipt,
) -> ArchivePublicationInspection:
    """Read content outside the DB write boundary; this never repairs or deletes files."""
    return await _file_work(lambda stop: _inspect(receipt, stop))


def _inspect(receipt: ArchivePublicationReceipt, stop: Event) -> ArchivePublicationInspection:
    _check_cancelled(stop)
    plan = receipt.plan
    fingerprint = _fingerprint(plan.target.path)
    digest = None
    if (
        fingerprint is not None
        and stat.S_ISREG(fingerprint[5])
        and fingerprint[2] in {plan.target.fingerprint[2], plan.stage_fingerprint[2]}
    ):
        _directories_unchanged(plan)
        digest = _digest(plan.target.path, fingerprint, stop)
    return ArchivePublicationInspection(receipt.operation_id, receipt.revision, fingerprint, digest)


def _published(plan: ArchivePublicationPlan, inspection: ArchivePublicationInspection) -> bool:
    actual, expected = inspection.fingerprint, plan.stage_fingerprint
    # Rename may change ctime. Identity, mode, size, mtime and actual bytes must agree.
    return bool(
        actual
        and actual[:4] == expected[:4]
        and actual[5] == expected[5]
        and inspection.digest == plan.output_digest
    )


async def reconcile_archive_publication(
    session: AsyncSession,
    receipt: ArchivePublicationReceipt,
    inspection: ArchivePublicationInspection,
) -> ArchivePublicationReceipt:
    """Fence the original publisher, then classify the inspected durable result.

    Published means only filesystem publication, not canonical DB finalization.
    Unknown content remains reserved for review; only a proven untouched original
    can release an intended reservation. No recovery path republishes a stage.
    """
    _clean_session(session)
    async with metadata_write_scope(session):
        row = await _locked_row(session, receipt.operation_id)
        if _receipt(row) != receipt or (inspection.operation_id, inspection.revision) != (
            receipt.operation_id,
            receipt.revision,
        ):
            raise ArchivePublicationError("publication_changed")
        if row.state in {PublicationState.FINALIZED, PublicationState.SETTLED}:
            return receipt
        _directories_unchanged(receipt.plan)
        if _fingerprint(receipt.plan.target.path) != inspection.fingerprint:
            raise ArchivePublicationError("inspection_changed")
        if row.state in {PublicationState.ABANDONED, PublicationState.REVIEW}:
            return receipt
        state = PublicationState.REVIEW
        if _published(receipt.plan, inspection):
            state = PublicationState.PUBLISHED
        elif (
            row.state is PublicationState.INTENDED
            and inspection.fingerprint == receipt.plan.target.fingerprint
            and inspection.digest == receipt.plan.source_digest
        ):
            state = PublicationState.ABANDONED
        if row.state is not state:
            row.state = state
            row.revision += 1
            if state is PublicationState.ABANDONED:
                row.active_file_id = None
                row.active_path_key = None
            await session.flush()
        return _receipt(row)
