"""Prove a missing issue link against the verified parent's catalog, never from XML alone."""

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.config import get_settings
from pullbox.core.archive_metadata import MAX_METADATA_BYTES, read_archive_metadata
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import ExternalIdentityRef, MetadataEntityKind, MetadataSource
from pullbox.schemas.metadata_sources import SourceCapability, SourceStatus
from pullbox.services.archive_metadata_binding import (
    ArchiveMetadataTarget,
    inspect_archive_metadata_target,
    lock_archive_metadata_binding,
    read_archive_metadata_binding,
    require_unowned_metadata_file,
    revalidate_archive_metadata_target,
)
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.services.issue_metadata_links import _registry
from pullbox.services.library_mutation_coordination import (
    lock_file_mutation_admission,
    require_no_archive_publication,
)
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_identity_attachment import attach_verified_identities
from pullbox.services.metadata_series_adoption import SourceIssueBatch, _request
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation


def _missing_issue(target: ArchiveMetadataTarget) -> ExternalIdentityRef | None:
    files = read_archive_metadata(target.path, "cbz", max_solid_scan_bytes=MAX_METADATA_BYTES)
    state = target.binding.metadata
    issue = state.issues[0]
    archive = reconcile_archive_metadata(files, story_baseline=issue.baseline)
    if archive.identity_conflicts or any(d.code != "unmapped_content" for d in archive.diagnostics):
        return None
    embedded = {row.identity for row in archive.evidence}
    unknown = embedded.difference(state.series.identities, issue.identities)
    if len(unknown) != 1 or not embedded.intersection(issue.identities):
        return None
    candidate = unknown.pop()
    if candidate.entity_kind is not MetadataEntityKind.ISSUE or any(
        ref.namespace == candidate.namespace for ref, _, _ in issue.claims
    ):
        return None
    for document in (archive.comicinfo, archive.metroninfo):
        number = document.issue.issue_number_text
        if (
            number is not None
            and normalize_issue_number_text(number) != issue.values.issue_number_text
        ):
            return None
    return candidate


async def _catalog(
    registry: MetadataSourceRegistry, source: MetadataSource, parent_id: str
) -> SourceIssueBatch | None:
    # A partial page cannot rule out a second edition with the same number.
    rows = []
    total = None
    for page in range(1, 6):
        result = await registry.issues(source, parent_id, page=page)
        data = result.data
        if result.status is not SourceStatus.OK or data is None or data.truncated:
            return None
        if total is None:
            total = data.total
        if total != data.total or total > 500 or not data.results:
            return None
        rows.extend(data.results)
        if data.next_page is None:
            if total != len(rows) or len({r.external_id for r in rows}) != total:
                return None
            return SourceIssueBatch(
                source, parent_id, tuple(rows), registry.runtime[source].policy.revision
            )
        if data.next_page != page + 1 or len(rows) >= total:
            return None
    return None


async def verify_embedded_issue(
    session: AsyncSession, series_id: int, issue_id: int, file_id: int
) -> bool:
    from pullbox.services.metadata_sync import enabled

    binding = await read_archive_metadata_binding(session, file_id, expected_issue_id=issue_id)
    if binding.metadata.series.local_id != series_id or not await enabled(session):
        return False
    gcd = get_settings().metadata_gcd_api_v2_enabled
    registry = await _registry(session, gcd_api_enabled=gcd)
    await session.commit()
    target = await inspect_archive_metadata_target(binding)
    candidate = await asyncio.to_thread(_missing_issue, target)
    if candidate is None:
        return False
    state = binding.metadata
    parent = next(
        (ref for ref in state.series.identities if ref.namespace == candidate.namespace), None
    )
    if parent is None:
        return False
    issue = state.issues[0]
    for policy in sorted(state.policies, key=lambda p: p.priority):
        source = policy.source
        if source.identity_namespace != candidate.namespace or registry._unavailable(
            source, capability=SourceCapability.ISSUE_LIST
        ):
            continue
        batch = await _catalog(registry, source, parent.external_id)
        if batch is None:
            continue
        if any(
            row.source != source
            or row.identity_namespace != candidate.namespace
            or row.series_external_id != parent.external_id
            for row in batch.issues
        ):
            return False
        matches = [
            row
            for row in batch.issues
            if normalize_issue_number_text(row.issue_number_text) == issue.values.issue_number_text
        ]
        if len(matches) != 1 or matches[0].external_id != candidate.external_id:
            return False
        row = matches[0]
        if any(
            cross.entity_kind != MetadataEntityKind.ISSUE
            or any(ref.namespace == cross.namespace and ref != cross for ref in issue.identities)
            for cross in row.cross_identities
        ):
            return False
        await lock_file_mutation_admission(session)
        async with metadata_write_scope(session):
            await ensure_no_active_import_file_mutation(session)
            await lock_archive_metadata_binding(session, binding)
            await require_no_archive_publication(session, target.path, include_descendants=False)
            await require_unowned_metadata_file(session, file_id)
            await asyncio.to_thread(target.check_unchanged)
            await revalidate_archive_metadata_target(session, target)
            if not await enabled(session):
                return False
            await attach_verified_identities(
                session, [_request(batch, row, candidate, issue_id)], require_current_ownership=True
            )
        await session.commit()
        return True
    return False
