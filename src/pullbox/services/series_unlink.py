"""Review all affected files before detaching a verified series provider."""

import asyncio
import hashlib
import hmac
import os
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from pathlib import Path
from zipfile import BadZipFile

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import ValidationError
from pullbox.core.file_safety import FileSafetyError
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.series_sidecar import unlink_series_sidecar
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication, PublicationState
from pullbox.schemas.issue_unlink import (
    SeriesUnlinkIssue,
    SeriesUnlinkPreview,
    UnlinkApproval,
    UnlinkRequest,
)
from pullbox.schemas.series_sidecar import SeriesSidecarTargetRead
from pullbox.services import series_sidecar as sidecar
from pullbox.services.archive_metadata_binding import (
    ArchiveMetadataBindingError,
    revalidate_archive_metadata_target,
)
from pullbox.services.archive_metadata_publication import (
    _published,
    _receipt,
    inspect_archive_publication,
)
from pullbox.services.archive_metadata_rendering import ArchiveMetadataRenderError
from pullbox.services.issue_unlink import (
    _admit,
    _file,
    _Review,
    issue_unlink,
    review_issue_unlink,
    unlink_preview,
)
from pullbox.services.issue_unlink_library import UnlinkBlockedError, apply_unlink, project_unlink
from pullbox.services.library_mutation_coordination import lock_file_mutation_admission
from pullbox.services.metadata_series_refresh_state import (
    SeriesRefreshState,
    read_series_refresh_state,
)
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.series_metadata_propagation_preview import (
    stable_propagation_evidence,
)
from pullbox.services.series_provider_sync import guard_issue_unlink
from pullbox.services.series_unlink_library import (
    STALE_SERIES,
    ParentProjection,
    apply_parent,
    parent_projection,
    removal_set,
)
from pullbox.utilities.executors.archive_metadata_staging import ArchiveMetadataStagingError
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation
from pullbox.utilities.job_queue_cancellation import drain_task


@dataclass(frozen=True)
class _Parent:
    removed: tuple[ExternalIdentityRef, ...]
    projection: ParentProjection
    evidence: bytes
    files: frozenset[int]
    issues: tuple[int, ...]
    folders: tuple[sidecar.SidecarTarget, ...]


def _folders(
    binding: sidecar.SidecarBinding, projection: ParentProjection
) -> tuple[sidecar.SidecarTarget, ...]:
    targets = []
    for location in binding.locations:
        if not location.managed:
            raise UnlinkBlockedError(
                location.reason or "Check the managed series folder before unlinking."
            )
        try:
            with sidecar._directory(location) as (fd, directories):
                sidecar._require_registered_folder(fd, location)
                previous, fingerprint = sidecar._existing(fd)
                content = (
                    unlink_series_sidecar(
                        previous, binding.snapshot, projection.snapshot, binding.updated_at
                    )
                    if previous is not None
                    else b""
                )
                action = "update" if previous is not None and previous != content else "unchanged"
                targets.append(
                    sidecar.SidecarTarget(
                        location,
                        directories,
                        previous,
                        fingerprint,
                        content,
                        SeriesSidecarTargetRead(directory=location.directory, action=action),
                    )
                )
        except (ValueError, OSError) as exc:
            raise UnlinkBlockedError(
                f"Review {location.directory}/series.json and folder permissions before unlinking. "
                "The file must be writable, not a link, and match this series."
            ) from exc
    return tuple(targets)


def _publish_folders(targets: tuple[sidecar.SidecarTarget, ...]) -> None:
    with ExitStack() as cleanup:
        staged = []
        for target in targets:
            if target.read.action != "update":
                continue
            fd, name = sidecar._stage(target)
            cleanup.callback(os.close, fd)
            cleanup.callback(_discard, fd, name)
            staged.append((target, fd, name))
        for target, fd, name in staged:
            sidecar._publish(target, fd, name)


def _discard(fd: int, name: str) -> None:
    with suppress(FileNotFoundError):
        os.unlink(name, dir_fd=fd)


async def _parent(
    db: AsyncSession, state: SeriesRefreshState, selected: ExternalIdentityRef
) -> _Parent:
    sid = state.series.local_id
    await guard_issue_unlink(db, sid, 0)
    removed = await removal_set(db, state, selected)
    projection = parent_projection(state.series, removed)
    binding = await sidecar._binding(db, sid)
    folders = await asyncio.to_thread(_folders, binding, projection)
    files = frozenset(
        await db.scalars(
            select(Issue.id)
            .join(LibraryFile, LibraryFile.issue_id == Issue.id)
            .where(Issue.series_id == sid)
        )
    )
    return _Parent(
        removed,
        projection,
        stable_propagation_evidence(state.series),
        files,
        tuple(i.local_id for i in state.issues),
        folders,
    )


async def _already_published(db: AsyncSession, sid: int, iid: int, parent: _Parent) -> bool:
    # A previous attempt can have removed the last issue identity. A journal
    # receipt permits skipping its exact output, never writing an unverified file.
    file_id = await _file(db, iid)
    if not file_id:
        return False
    file = await db.get(LibraryFile, file_id)
    row = await db.scalar(
        select(ArchiveMetadataPublication)
        .where(ArchiveMetadataPublication.library_file_id == file_id)
        .order_by(ArchiveMetadataPublication.id.desc())
        .limit(1)
    )
    if not file or not row or row.state != PublicationState.FINALIZED:
        return False
    receipt = _receipt(row)
    plan = receipt.plan
    binding = plan.target.binding
    if (
        plan.unlink is None
        or plan.unlink.series_after != parent.projection.snapshot
        or plan.issue.identities
        or binding.metadata.series.local_id != sid
        or binding.metadata.issues[0].local_id != iid
        or binding.file_path != file.file_path
        or binding.library_root_id != file.library_root_id
        or file.file_hash != plan.output_digest
        or set(plan.series.identities) - set(parent.projection.snapshot.identities)
        != set(parent.removed)
    ):
        return False
    await db.rollback()
    return _published(plan, await inspect_archive_publication(receipt))


async def _plan(
    db: AsyncSession, sid: int, actor: int, body: UnlinkRequest
) -> tuple[_Parent, SeriesUnlinkPreview, dict[int, _Review]]:
    selected = ExternalIdentityRef(body.namespace, MetadataEntityKind.SERIES, body.external_id)
    state = await read_series_refresh_state(db, sid)
    parent = await _parent(db, state, selected)
    namespaces = {r.namespace for r in parent.removed}
    await db.rollback()
    issues = []
    unchanged: dict[int, _Review] = {}
    request = UnlinkRequest(namespace=body.namespace, external_id=body.external_id)
    for member in state.issues:
        number = member.values.issue_number_text or str(member.local_id)
        matches = [r for r in member.identities if r.namespace in namespaces]
        if any(r.namespace in namespaces and r not in matches for r, _, _ in member.claims) or (
            IdentityNamespace.COMICVINE in namespaces
            and member.comicvine_id is not None
            and not any(
                r.namespace == IdentityNamespace.COMICVINE
                and r.external_id == str(member.comicvine_id)
                for r in matches
            )
        ):
            raise UnlinkBlockedError(
                f"Review the provider links on issue #{number} before unlinking this series."
            )
        if not matches and member.local_id not in parent.files:
            continue
        try:
            if not member.claims and await _already_published(db, sid, member.local_id, parent):
                continue
            if member.local_id not in parent.files:
                child = SeriesRefreshState(state.series, (member,), state.policies)
                intent, after = await project_unlink(
                    db, child, None, actor, parent.projection.snapshot
                )
                review = unlink_preview(intent, after)
            else:
                checked = await review_issue_unlink(
                    db, member.local_id, actor, request, series_after=parent.projection.snapshot
                )
                review = checked.preview
                if not review.documents and review.removed:
                    unchanged[member.local_id] = checked
            if not review.removed and not review.documents:
                continue
        except UnlinkBlockedError as exc:
            raise UnlinkBlockedError(f"Issue #{number}: {exc}") from exc
        except (
            ArchiveMetadataBindingError,
            ArchiveMetadataRenderError,
            FileSafetyError,
            BadZipFile,
            ValueError,
            OSError,
            ValidationError,
        ) as exc:
            raise UnlinkBlockedError(
                f"Issue #{number}: check its provider links and file metadata. "
                "Unlinking requires a verified, writable managed CBZ or ZIP."
            ) from exc
        issues.append(
            SeriesUnlinkIssue(issue_id=member.local_id, number=number, **review.model_dump())
        )
    proof = hashlib.sha256(parent.evidence)
    proof.update(f"{sid}:{actor}:{parent.issues}:{sorted(parent.files)}".encode())
    proof.update(parent.projection.snapshot.model_dump_json().encode())
    for target in parent.folders:
        proof.update(repr((target.location, target.directories, target.fingerprint)).encode())
        proof.update(hashlib.sha256(target.previous or b"").digest())
        proof.update(hashlib.sha256(target.content).digest())
    preview = SeriesUnlinkPreview(
        removed=parent.removed,
        cleared=parent.projection.cleared,
        preserved=parent.projection.preserved,
        issues=tuple(issues),
        sidecars=tuple(
            str(Path(t.location.directory) / "series.json")
            for t in parent.folders
            if t.read.action == "update"
        ),
        review_key="",
    )
    proof.update(preview.model_dump_json().encode())
    await db.rollback()
    return parent, preview.model_copy(update={"review_key": proof.hexdigest()}), unchanged


async def _finish(
    db: AsyncSession,
    sid: int,
    actor: int,
    parent: _Parent,
    plan: SeriesUnlinkPreview,
    unchanged: dict[int, _Review],
) -> None:
    async with metadata_write_scope(db):
        await lock_file_mutation_admission(db)
        await ensure_no_active_import_file_mutation(db)
        await db.execute(select(Series.id).where(Series.id == sid).with_for_update())
        await db.execute(
            select(Issue.id).where(Issue.series_id == sid).order_by(Issue.id).with_for_update()
        )
        state = await read_series_refresh_state(db, sid)
        if await _parent(db, state, parent.removed[0]) != parent:
            raise UnlinkBlockedError(STALE_SERIES)
        by_id = {row.issue_id: row for row in plan.issues}
        for member in state.issues:
            row = by_id.get(member.local_id)
            if not row or row.documents:
                continue
            child = SeriesRefreshState(state.series, (member,), state.policies)
            intent, after = await project_unlink(db, child, None, actor, parent.projection.snapshot)
            if member.local_id in parent.files:
                checked = unchanged[member.local_id]
                target = checked.target
                if not target or (intent, after) != (checked.intent, checked.after):
                    raise UnlinkBlockedError(STALE_SERIES)
                await _admit(db, checked)
                await revalidate_archive_metadata_target(db, target)
                await asyncio.to_thread(target.check_unchanged)
            elif not hmac.compare_digest(row.review_key, unlink_preview(intent, after).review_key):
                raise UnlinkBlockedError(STALE_SERIES)
            await apply_unlink(db, child, intent, after)
        await apply_parent(
            db, state, parent.removed, parent.projection.snapshot, actor, plan.review_key
        )
        await drain_task(asyncio.create_task(asyncio.to_thread(_publish_folders, parent.folders)))
    await db.commit()


async def series_unlink(
    db: AsyncSession, sid: int, actor: int, body: UnlinkRequest
) -> SeriesUnlinkPreview:
    parent, plan, unchanged = await _plan(db, sid, actor, body)
    if not isinstance(body, UnlinkApproval):
        return plan
    if not hmac.compare_digest(body.review_key, plan.review_key):
        raise UnlinkBlockedError(STALE_SERIES)
    # Journal each real file separately. Never remove the parent while children remain.
    completed = 0
    try:
        for row in plan.issues:
            if not row.documents:
                continue
            request = UnlinkApproval(
                namespace=body.namespace, external_id=body.external_id, review_key=row.review_key
            )
            await issue_unlink(
                db, row.issue_id, actor, request, series_after=parent.projection.snapshot
            )
            completed += 1
        await _finish(db, sid, actor, parent, plan, unchanged)
    except (
        ArchiveMetadataBindingError,
        ArchiveMetadataRenderError,
        ArchiveMetadataStagingError,
        FileSafetyError,
        BadZipFile,
        ValueError,
        OSError,
        ValidationError,
    ) as exc:
        raise UnlinkBlockedError(
            f"Unlink stopped after {completed} comic file checks. Completed changes are kept. "
            "Check recovery and preview the series again."
        ) from exc
    return plan
