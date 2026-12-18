"""Review a single provider removal, with the same file journal as the issue editor."""

import asyncio
import hashlib
import hmac
from dataclasses import dataclass
from threading import Event
from uuid import uuid4
from zipfile import ZipFile

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pullbox.core.archive_metadata import read_archive_metadata
from pullbox.core.file_safety import get_archive_size_limit_bytes
from pullbox.core.metadata_identity import ExternalIdentityRef, MetadataEntityKind
from pullbox.models import LibraryFile
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication, PublicationState
from pullbox.schemas.issue_unlink import (
    UnlinkApproval,
    UnlinkIntent,
    UnlinkPreview,
    UnlinkReplacement,
    UnlinkRequest,
)
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.services.archive_metadata_binding import (
    ArchiveMetadataTarget,
    inspect_archive_metadata_target,
    read_archive_metadata_binding,
    require_unowned_metadata_file,
    revalidate_archive_metadata_target,
)
from pullbox.services.archive_metadata_finalization import finalize_archive_publication
from pullbox.services.archive_metadata_publication import (
    _digest,
    inspect_archive_publication,
    prepare_archive_publication,
    publish_archive_publication,
    record_archive_publication,
)
from pullbox.services.archive_metadata_writing import validate_metadata_archive_members
from pullbox.services.issue_file_metadata import recover_file_metadata
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.services.issue_metadata_editor import display_editor_value
from pullbox.services.issue_unlink_library import (
    STALE,
    UnlinkBlockedError,
    apply_unlink,
    project_unlink,
)
from pullbox.services.issue_unlink_xml import unlink_documents
from pullbox.services.library_mutation_coordination import lock_file_mutation_admission
from pullbox.services.metadata_editor_origins import origin_label
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.series_metadata_propagation_preview import (
    canonical_snapshot,
    stable_propagation_evidence,
)
from pullbox.utilities.executors.archive_metadata_staging import stage_cbz_metadata_interruptible
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation
from pullbox.utilities.job_queue_cancellation import drain_task


@dataclass(frozen=True)
class _Review:
    preview: UnlinkPreview
    intent: UnlinkIntent
    series: MetadataSnapshot
    before: MetadataSnapshot
    after: MetadataSnapshot
    target: ArchiveMetadataTarget | None
    digest: str
    limit: int


async def _file(db: AsyncSession, iid: int) -> int | None:
    files = (
        await db.scalars(select(LibraryFile.id).where(LibraryFile.issue_id == iid).limit(2))
    ).all()
    if len(files) > 1:
        raise UnlinkBlockedError(
            "More than one file is registered for this issue. Review the files before unlinking."
        )
    if not files:
        return None
    if await db.scalar(
        select(ArchiveMetadataPublication.id).where(
            ArchiveMetadataPublication.active_file_id == files[0]
        )
    ):
        raise UnlinkBlockedError(
            "This comic has an unfinished file update. Complete recovery before unlinking."
        )
    await require_unowned_metadata_file(db, files[0])
    return files[0]


def _inspect(
    target: ArchiveMetadataTarget,
    limit: int,
    series: MetadataSnapshot,
    before: MetadataSnapshot,
    after: MetadataSnapshot,
    series_after: MetadataSnapshot | None,
) -> tuple[str, tuple[str, ...]]:
    target.check_unchanged()
    if target.path.lstat().st_nlink != 1:
        raise UnlinkBlockedError(
            "This comic has multiple hard links. Review the copies before unlinking."
        )
    with ZipFile(target.path) as archive:
        validate_metadata_archive_members(archive.infolist(), limit, True)
    files = read_archive_metadata(
        target.path, "cbz", max_solid_scan_bytes=4 * 1024 * 1024, inspect_pages=True
    )
    ci, mi = unlink_documents(series, before, after, files, series_after)
    changed = tuple(
        f.name for f, data in ((files.comicinfo, ci), (files.metroninfo, mi)) if f.payload != data
    )
    return _digest(target.path, target.fingerprint, Event()), changed


async def review_issue_unlink(
    db: AsyncSession,
    iid: int,
    actor: int,
    request: UnlinkRequest,
    series_after: MetadataSnapshot | None = None,
) -> _Review:
    ref = ExternalIdentityRef(request.namespace, MetadataEntityKind.ISSUE, request.external_id)
    file_id = await _file(db, iid)
    binding = (
        await read_archive_metadata_binding(db, file_id, expected_issue_id=iid) if file_id else None
    )
    state = binding.metadata if binding else await issue_editor_state(db, iid)
    intent, after = await project_unlink(db, state, ref, actor, series_after)
    before = canonical_snapshot(state.issues[0], MetadataEntityKind.ISSUE)
    series = canonical_snapshot(state.series, MetadataEntityKind.SERIES)
    limit = await get_archive_size_limit_bytes(db) if binding else 0
    await db.rollback()
    target = None
    digest = ""
    documents: tuple[str, ...] = ()
    if binding:
        target = await inspect_archive_metadata_target(binding)
        digest, documents = await asyncio.to_thread(
            _inspect, target, limit, series, before, after, series_after
        )
    preview = unlink_preview(intent, after, target, digest, limit, documents)
    return _Review(preview, intent, series, before, after, target, digest, limit)


def unlink_preview(
    intent: UnlinkIntent,
    after: MetadataSnapshot,
    target: ArchiveMetadataTarget | None = None,
    digest: str = "",
    limit: int = 0,
    documents: tuple[str, ...] = (),
) -> UnlinkPreview:
    proof = hashlib.sha256(intent.model_dump_json().encode())
    proof.update(after.model_dump_json().encode())
    if target:
        proof.update(stable_propagation_evidence(target))
        proof.update(f"{digest}:{limit}:{documents}".encode())
    return UnlinkPreview(
        removed=intent.removed,
        cleared=intent.cleared,
        replaced=intent.replaced,
        replacements=tuple(
            UnlinkReplacement(
                field=o.field,
                source=origin_label(o) or "Linked provider",
                value=display_editor_value(getattr(after.values, o.field))
                if o.field != "image_url"
                else "Provider cover",
            )
            for o in after.origins
            if o.field in intent.replaced
        ),
        preserved=intent.preserved,
        stories=len(intent.stories),
        file_name=target.path.name if target else None,
        documents=documents,
        review_key=proof.hexdigest(),
    )


async def _admit(db: AsyncSession, review: _Review) -> None:
    await lock_file_mutation_admission(db)
    await ensure_no_active_import_file_mutation(db)
    if review.target:
        if await get_archive_size_limit_bytes(db) != review.limit:
            raise UnlinkBlockedError(STALE)
        await require_unowned_metadata_file(db, review.target.binding.library_file_id)


async def _publish(
    factory: async_sessionmaker[AsyncSession], review: _Review, target: ArchiveMetadataTarget
) -> None:
    operation = uuid4()
    try:
        async with stage_cbz_metadata_interruptible(
            target.path,
            target.path.parent,
            review.intent.series_after or review.series,
            review.after,
            max_uncompressed_bytes=review.limit,
            previous_series=review.series if review.intent.series_after else None,
            previous_issue=review.before,
            unlink_issue=True,
        ) as staged:
            plan = await prepare_archive_publication(
                target, staged, review.series, review.after, unlink=review.intent
            )
            if plan.source_digest != review.digest:
                raise UnlinkBlockedError(STALE)
            async with factory.begin() as db:
                await _admit(db, review)
                await record_archive_publication(db, plan, operation)
            async with factory.begin() as db:
                receipt = await publish_archive_publication(db, operation)
            inspection = await inspect_archive_publication(receipt)
            async with factory.begin() as db:
                await finalize_archive_publication(db, receipt, inspection)
    except BaseException:
        if (
            await drain_task(asyncio.create_task(recover_file_metadata(factory, operation)))
            == PublicationState.FINALIZED
        ):
            return
        raise


async def issue_unlink(
    db: AsyncSession,
    iid: int,
    actor: int,
    request: UnlinkRequest,
    *,
    series_after: MetadataSnapshot | None = None,
) -> UnlinkPreview:
    review = await review_issue_unlink(db, iid, actor, request, series_after)
    if not isinstance(request, UnlinkApproval):
        return review.preview
    if not hmac.compare_digest(request.review_key, review.preview.review_key):
        raise UnlinkBlockedError(STALE)
    target = review.target
    if target and review.preview.documents:
        await _publish(async_sessionmaker(db.bind, expire_on_commit=False), review, target)
    else:
        async with metadata_write_scope(db):
            await _admit(db, review)
            state = await issue_editor_state(db, iid, lock=True)
            if await _file(db, iid) != (target.binding.library_file_id if target else None):
                raise UnlinkBlockedError(STALE)
            if target:
                await revalidate_archive_metadata_target(db, target)
                await asyncio.to_thread(target.check_unchanged)
            if await project_unlink(
                db, state, next(iter(review.intent.removed), None), actor, series_after
            ) != (
                review.intent,
                review.after,
            ):
                raise UnlinkBlockedError(STALE)
            await apply_unlink(db, state, review.intent, review.after)
        await db.commit()
    return review.preview
