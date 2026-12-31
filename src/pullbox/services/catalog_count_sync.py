"""Verify catalog count corrections without ever deriving a library count from a file."""

from dataclasses import dataclass

from sqlalchemy import String, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.archive_metadata import ArchiveMetadataFiles
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication, PublicationState
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.models.series import IssueCatalogState
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.services.archive_metadata_binding import ArchiveMetadataTarget
from pullbox.services.archive_metadata_publication import (
    ArchivePublicationError,
    ArchivePublicationPlan,
    _digest,
    _file_work,
    _receipt,
)
from pullbox.services.archive_metadata_reconciliation import (
    ArchiveMetadataReconciliation,
    reconcile_archive_metadata,
)
from pullbox.services.archive_series_metadata import verified_count_pair, verified_metron_pair
from pullbox.services.legacy_import_count import legacy_import_digest
from pullbox.services.metadata_catalog_checkpoints import load_catalog_checkpoint
from pullbox.services.metadata_series_refresh_state import RefreshEntityState, SeriesRefreshState

COUNT_PATHS = frozenset({"ComicInfo/Count[1]", "MetronInfo/Series[1]/IssueCount[1]"})


def managed_count(snapshot: MetadataSnapshot, *, derived: bool = False) -> bool:
    # Older published snapshots attributed the count directly to the catalog source.
    return any(
        origin.field == "issue_count"
        and not origin.user_override
        and (origin.derivation == "catalog" or (not derived and origin.source is not None))
        for origin in snapshot.origins
    )


async def complete_count(
    session: AsyncSession, parent: RefreshEntityState, *, legacy_previous: int | None = None
) -> bool:
    """Check the saved catalog, not an advisory provider total or the number of files."""
    count = parent.values.issue_count
    baseline = parent.baseline
    if (
        not count
        or not baseline
        or baseline.values.issue_count != count
        or "issue_count" in parent.overrides
        or not baseline.identities
        or not set(baseline.identities) <= set(parent.identities)
    ):
        return False
    derived = managed_count(baseline, derived=True)
    reduction = legacy_previous is not None and legacy_previous > count
    if not derived:
        if legacy_previous is None:
            return False
        origin = next((o for o in baseline.origins if o.field == "issue_count"), None)
        if (
            not origin
            or origin.user_override
            or origin.derivation
            or origin.copied_from
            or origin.embedded_documents
            or origin.passive_release
        ):
            return False
        if origin.source is None:
            # The matching full import group independently proves the older, unattributed count.
            if not reduction:
                return False
        else:
            # A matching provider total can retain its attribution after a full refresh.
            # An advisory total alone, or a stale checkpoint, is not evidence.
            if origin.source.identity_namespace != IdentityNamespace.COMICVINE:
                return False
            checkpoint = await load_catalog_checkpoint(session, parent.local_id, origin.source)
            if not checkpoint or checkpoint.full_synced_at < origin.observed_at:
                return False
    series = await session.get(Series, parent.local_id, populate_existing=True)
    if (
        series is None
        or series.issue_catalog_state != IssueCatalogState.COMPLETE
        or series.issue_catalog_error
        or series.catalog_exclusions
        or series.issue_count != count
    ):
        return False
    verified = select(IssueExternalIdentity.id).where(
        IssueExternalIdentity.issue_id == Issue.id,
        IssueExternalIdentity.identity_namespace.in_(
            [ref.namespace for ref in baseline.identities]
        ),
        IssueExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
    )
    if reduction or not derived:
        verified = verified.where(
            IssueExternalIdentity.identity_namespace == IdentityNamespace.COMICVINE,
            IssueExternalIdentity.external_id == cast(Issue.comicvine_id, String),
        )
    if reduction:
        # The historical calculation includes siblings. A later relink breaks that proof.
        verified = verified.where(IssueExternalIdentity.revision == 1)
    total, confirmed = (
        await session.execute(
            select(func.count(), func.count().filter(verified.exists()))
            .select_from(Issue)
            .where(Issue.series_id == parent.local_id)
        )
    ).one()
    return bool(total == confirmed == count)


def pack_output_receipt(
    file: LibraryFile, digest: str, metadata: SeriesRefreshState | None, count: int | None
) -> dict[str, object]:
    """Only the paired pack writer has a locked, verified identity set for each member."""
    receipt: dict[str, object] = {
        "writer": "paired" if metadata else "comicinfo",
        "sha256": digest,
        "library_file_id": file.id,
        "library_root_id": file.library_root_id,
        "path": file.file_path,
        "issue_id": file.issue_id,
    }
    if metadata is None or not count:
        return receipt
    parent, issue = metadata.series, metadata.issues[0]
    receipt["catalog"] = {
        "series_id": parent.local_id,
        "issue_number": issue.values.issue_number_text,
        "issue_count": count,
        "claims": sorted(
            [ref.entity_kind.value, ref.namespace.value, ref.external_id, revision]
            for entity in (parent, issue)
            for ref, _, revision in entity.claims
        ),
    }
    return receipt


def record_pack_output(
    file: LibraryFile, signature: dict[str, int | str], metadata: SeriesRefreshState | None
) -> None:
    if any(
        file.source_signature.get(key) != signature[key]
        for key in ("device", "inode", "size", "mtime_ns")
    ):
        raise ValueError("Pack output changed during registration.")
    count = None
    if metadata:
        parent = metadata.series
        if (
            parent.baseline
            and parent.baseline.values.issue_count == parent.values.issue_count
            and managed_count(parent.baseline, derived=True)
        ):
            count = parent.values.issue_count
    receipt = pack_output_receipt(file, str(signature["content_digest"]), metadata, count)
    file.naming_snapshot = {**file.naming_snapshot, "direct_pack_output": receipt}


async def _pack_digest(
    session: AsyncSession, target: ArchiveMetadataTarget, previous: int
) -> str | None:
    binding = target.binding
    file = await session.scalar(
        select(LibraryFile)
        .where(
            LibraryFile.id == binding.library_file_id,
            LibraryFile.library_root_id == binding.library_root_id,
            LibraryFile.issue_id == binding.metadata.issues[0].local_id,
            LibraryFile.file_path == str(target.path),
        )
        .execution_options(populate_existing=True)
    )
    if not file or not isinstance(file.naming_snapshot, dict):
        return None
    receipt = file.naming_snapshot.get("direct_pack_output")
    if not isinstance(receipt, dict):
        return None
    digest = receipt.get("sha256")
    if (
        not isinstance(digest, str)
        or len(digest) != 64
        or file.file_hash not in (None, digest)
        or receipt != pack_output_receipt(file, digest, binding.metadata, previous)
        or not await complete_count(session, binding.metadata.series)
    ):
        return None
    return digest


def _matches_file(plan: ArchivePublicationPlan, target: ArchiveMetadataTarget) -> bool:
    old, binding = plan.target.binding, target.binding
    return (
        plan.target.path == target.path
        and old.library_file_id == binding.library_file_id
        and old.library_root_id == binding.library_root_id
        and old.metadata.series.local_id == binding.metadata.series.local_id
        and len(old.metadata.issues) == 1
        and old.metadata.issues[0].local_id == binding.metadata.issues[0].local_id
        and plan.issue.values.issue_number_text
        == binding.metadata.issues[0].values.issue_number_text
    )


def _published_count(plan: ArchivePublicationPlan, previous: int) -> bool:
    return (
        not plan.unlink
        and not plan.identity_only
        and plan.series.values.issue_count == previous
        and (plan.propagation_fields is None or "issue_count" in plan.propagation_fields)
        and (managed_count(plan.series) or plan.previous_catalog_count is not None)
    )


async def _count_before_unlink(
    session: AsyncSession,
    publication_id: int,
    plan: ArchivePublicationPlan,
    target: ArchiveMetadataTarget,
    previous: int,
) -> bool:
    # Unlink preserves the embedded count. Its library snapshot is not evidence of
    # the number in the file. Follow only the immediately preceding verified write.
    intent = plan.unlink
    assert intent is not None
    before = plan.target.binding.metadata
    current = target.binding.metadata
    removed = set(intent.removed)
    if (
        not removed
        or (
            intent.series_after
            and intent.series_after.values.issue_count != before.series.values.issue_count
        )
        or set(before.issues[0].identities) - removed != set(plan.issue.identities)
        or {ref.namespace for ref in removed}
        & {ref.namespace for ref in current.issues[0].identities}
    ):
        return False
    row = await session.scalar(
        select(ArchiveMetadataPublication)
        .where(
            ArchiveMetadataPublication.library_file_id == target.binding.library_file_id,
            ArchiveMetadataPublication.state == PublicationState.FINALIZED,
            ArchiveMetadataPublication.id < publication_id,
        )
        .order_by(ArchiveMetadataPublication.id.desc())
        .limit(1)
    )
    if not row:
        return False
    try:
        writer = _receipt(row).plan
    except ArchivePublicationError:
        return False
    retained = set(writer.issue.identities) & set(plan.issue.identities)
    return (
        writer.output_digest == plan.source_digest
        and _matches_file(writer, target)
        and _published_count(writer, previous)
        and bool(writer.series.identities)
        and set(writer.series.identities) <= set(before.series.identities)
        and set(writer.series.identities) <= set(current.series.identities)
        and set(writer.issue.identities) <= set(before.issues[0].identities)
        and any(
            ref.namespace == parent.namespace
            for ref in retained
            for parent in writer.series.identities
        )
    )


async def previous_output(
    session: AsyncSession,
    target: ArchiveMetadataTarget,
    previous: int,
    *,
    paired: bool | None = None,
) -> str | None:
    """Inspect only the source's proof type; at publication recheck by exact source hash."""
    binding = target.binding
    parent = binding.metadata.series
    issue = binding.metadata.issues[0]
    current = parent.values.issue_count
    if not current or previous <= 0 or previous == current:
        return None
    row = (
        await session.execute(
            select(ArchiveMetadataPublication, LibraryFile.file_hash)
            .join(LibraryFile, LibraryFile.id == ArchiveMetadataPublication.library_file_id)
            .where(
                LibraryFile.id == binding.library_file_id,
                ArchiveMetadataPublication.state == PublicationState.FINALIZED,
            )
            .order_by(ArchiveMetadataPublication.id.desc())
            .limit(1)
        )
    ).first()
    if not row:
        if paired is not False and previous < current:
            digest = await _pack_digest(session, target, previous)
            if digest or paired is True:
                return digest
        if paired is not True or previous > current:
            digest = await legacy_import_digest(session, target, previous=previous)
            if digest and await complete_count(session, parent, legacy_previous=previous):
                return digest
        return None
    if paired is False or previous > current:
        return None
    try:
        plan = _receipt(row[0]).plan
    except ArchivePublicationError:
        return None
    if (
        plan.output_digest != row[1]
        or not _matches_file(plan, target)
        or not plan.series.identities
        or not set(plan.series.identities) <= set(parent.identities)
        or not plan.issue.identities
        or not set(plan.issue.identities) <= set(issue.identities)
    ):
        return None
    if plan.unlink:
        if not await _count_before_unlink(session, row[0].id, plan, target, previous):
            return None
    elif not _published_count(plan, previous):
        return None
    return plan.output_digest if await complete_count(session, parent) else None


async def earlier_series_snapshot(
    session: AsyncSession, parent: RefreshEntityState
) -> MetadataSnapshot | None:
    """Find independent evidence for a sidecar left behind by a previous refresh."""
    baseline = parent.baseline
    if not baseline or not managed_count(baseline, derived=True):
        return None
    origin = next(row for row in baseline.origins if row.field == "issue_count")
    row = await session.scalar(
        select(ArchiveMetadataPublication)
        .join(LibraryFile, LibraryFile.id == ArchiveMetadataPublication.library_file_id)
        .join(Issue, Issue.id == LibraryFile.issue_id)
        .where(
            Issue.series_id == parent.local_id,
            ArchiveMetadataPublication.state == PublicationState.FINALIZED,
            ArchiveMetadataPublication.created_at <= origin.observed_at,
        )
        .order_by(ArchiveMetadataPublication.id.desc())
        .limit(1)
    )
    if row is None:
        return None
    try:
        plan = _receipt(row).plan
    except ArchivePublicationError:
        return None
    old = plan.target.binding.metadata.series
    if (
        old.local_id != parent.local_id
        or not 0 < (old.values.issue_count or 0) < (parent.values.issue_count or 0)
        or not old.baseline
        or old.baseline.values.issue_count != old.values.issue_count
        or not managed_count(old.baseline)
        or not old.baseline.identities
        or not set(old.baseline.identities) <= set(parent.identities)
        or not await complete_count(session, parent)
    ):
        return None
    return old.baseline


@dataclass(frozen=True)
class CountInspection:
    differs: bool
    previous: int | None = None
    registered_digest: str | None = None
    missing_checksum: bool = False


def _identified_member(
    metadata: SeriesRefreshState, archive: ArchiveMetadataReconciliation
) -> bool:
    parent, issue = metadata.series, metadata.issues[0]
    number = issue.values.issue_number_text
    if (
        not number
        or not parent.baseline
        or archive.files.comicinfo.diagnostics
        or archive.files.metroninfo.diagnostics
        or any(d.code != "unmapped_content" for d in archive.diagnostics)
        or archive.comicinfo.issue.issue_number_text != number
        or (
            archive.files.metroninfo.payload
            and archive.metroninfo.issue.issue_number_text != number
        )
    ):
        return False
    return verified_count_pair(parent.baseline.identities, issue.identities, archive)


async def _registered_count(
    session: AsyncSession,
    target: ArchiveMetadataTarget,
    previous: int,
    *,
    pending_id: int | None = None,
) -> CountInspection:
    """Recheck the managed registration and catalog without any file I/O under the write lock."""
    from pullbox.services.rescan_checksums import registered_file_digest

    binding = target.binding
    parent, issue = binding.metadata.series, binding.metadata.issues[0]
    if not parent.values.issue_count or not 0 < previous < parent.values.issue_count:
        return CountInspection(True)
    file = await session.get(LibraryFile, binding.library_file_id, populate_existing=True)
    if (
        not file
        or file.issue_id != issue.local_id
        or file.library_root_id != binding.library_root_id
        or file.file_path != str(target.path)
        or not isinstance(file.naming_snapshot, dict)
        # A damaged or mismatched pack receipt must stay in review.
        or "direct_pack_output" in file.naming_snapshot
    ):
        return CountInspection(True)
    series = file.naming_snapshot.get("series")
    member = file.naming_snapshot.get("issue")
    if (
        not isinstance(series, dict)
        or not isinstance(member, dict)
        or series.get("id") != parent.local_id
        or member.get("id") != issue.local_id
        or member.get("issue_number_text") != issue.values.issue_number_text
        or not await complete_count(session, parent)
    ):
        return CountInspection(True)
    digest = await registered_file_digest(session, file, pending_id=pending_id)
    return CountInspection(
        True,
        registered_digest=digest,
        missing_checksum=not digest and not (file.source_signature or {}).get("content_digest"),
    )


async def inspect_count(
    session: AsyncSession, target: ArchiveMetadataTarget, files: ArchiveMetadataFiles
) -> CountInspection:
    """Prefer an intact writer receipt. A registered file can independently prove growth."""
    import asyncio

    if not files.comicinfo.payload:
        return CountInspection(False)
    paired = bool(files.metroninfo.payload)
    if not paired and (
        files.comicinfo.diagnostics or files.metroninfo.entry_count or files.metroninfo.diagnostics
    ):
        return CountInspection(False)
    metadata = target.binding.metadata
    archive = await asyncio.to_thread(
        reconcile_archive_metadata, files, story_baseline=metadata.issues[0].baseline
    )
    ci = archive.comicinfo.series.issue_count
    mi = archive.metroninfo.series.issue_count
    current = metadata.series.values.issue_count
    if ci in (None, current) and mi in (None, current):
        return CountInspection(False)
    if not ci or not current or ci == current:
        return CountInspection(True)
    # The legacy importer wrote ComicInfo only. Never reduce a count supplied by MetronInfo.
    if ci > current and (
        mi is not None or files.comicinfo.diagnostics or files.metroninfo.diagnostics
    ):
        return CountInspection(True)
    check_receipt = True
    if ci < current and paired and ci != mi:
        if (
            mi is not None
            or files.comicinfo.diagnostics
            or files.metroninfo.diagnostics
            or any(d.code != "unmapped_content" for d in archive.diagnostics)
        ):
            return CountInspection(True)
        # A ComicInfo-only import receipt still requires an exact Metron pair.
        check_receipt = verified_metron_pair(
            metadata.series.identities, metadata.issues[0].identities, archive
        )
        paired = False
    digest = await previous_output(session, target, ci, paired=paired) if check_receipt else None
    registration = CountInspection(True)
    if not digest and ci < current and _identified_member(metadata, archive):
        registration = await _registered_count(session, target, ci)
        digest = registration.registered_digest
    await session.commit()
    if (
        digest
        and await _file_work(lambda stop: _digest(target.path, target.fingerprint, stop)) == digest
    ):
        return CountInspection(True, ci, registration.registered_digest)
    return CountInspection(True, missing_checksum=registration.missing_checksum)


async def require_count_proof(
    session: AsyncSession,
    target: ArchiveMetadataTarget,
    previous: int,
    source_digest: str,
    *,
    registered: bool = False,
    pending_id: int,
) -> None:
    digest = (
        (
            await _registered_count(session, target, previous, pending_id=pending_id)
        ).registered_digest
        if registered
        else await previous_output(session, target, previous)
    )
    if digest != source_digest:
        raise ArchivePublicationError("approval_changed")
