"""Prove embedded IDs independently against provider catalogs, never from XML alone."""

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.config import get_settings
from pullbox.core.archive_metadata import MAX_METADATA_BYTES, read_archive_metadata
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.core.metadata_identity_events import IdentityEventRequest
from pullbox.schemas.metadata_sources import (
    ProviderIssueRead,
    ProviderSeriesRead,
    SourceCapability,
    SourceStatus,
)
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
from pullbox.services.metadata_series_refresh_state import SeriesRefreshState
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation


def _missing_ids(target: ArchiveMetadataTarget) -> set[ExternalIdentityRef]:
    files = read_archive_metadata(target.path, "cbz", max_solid_scan_bytes=MAX_METADATA_BYTES)
    state = target.binding.metadata
    issue = state.issues[0]
    archive = reconcile_archive_metadata(files, story_baseline=issue.baseline)
    if archive.identity_conflicts or any(d.code != "unmapped_content" for d in archive.diagnostics):
        return set()
    embedded = {row.identity for row in archive.evidence}
    unknown = embedded.difference(state.series.identities, issue.identities)
    if not embedded.intersection(issue.identities):
        return set()
    for candidate in unknown:
        entity = state.series if candidate.entity_kind is MetadataEntityKind.SERIES else issue
        if any(ref.namespace == candidate.namespace for ref, _, _ in entity.claims):
            return set()
    for document in (archive.comicinfo, archive.metroninfo):
        number = document.issue.issue_number_text
        if (
            number is not None
            and normalize_issue_number_text(number) != issue.values.issue_number_text
        ):
            return set()
    return unknown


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


def _consistent(
    row: ProviderSeriesRead | ProviderIssueRead,
    known: tuple[ExternalIdentityRef, ...],
    kind: MetadataEntityKind,
) -> bool:
    return all(
        cross.entity_kind is kind
        and all(ref.namespace != cross.namespace or ref == cross for ref in known)
        for cross in row.cross_identities
    )


async def _metron_proof(
    registry: MetadataSourceRegistry,
    state: SeriesRefreshState,
    parent: ExternalIdentityRef,
    candidate: ExternalIdentityRef,
) -> tuple[ProviderSeriesRead, ProviderIssueRead] | None:
    """A new parent requires both crosswalks back to our verified Comic Vine links."""
    source = MetadataSource.METRON_API
    if any(
        registry._unavailable(source, capability=cap)
        for cap in (
            SourceCapability.SERIES_DETAILS,
            SourceCapability.ISSUE_DETAILS,
            SourceCapability.ISSUE_LIST,
        )
    ):
        return None
    series, issue = state.series, state.issues[0]
    if not series.comicvine_id or not issue.comicvine_id:
        return None
    result = await registry.series(source, parent.external_id)
    profile = result.data
    if (
        result.status is not SourceStatus.OK
        or not profile
        or profile.source != source
        or profile.identity_namespace != parent.namespace
        or profile.external_id != parent.external_id
        or not _consistent(profile, series.identities, MetadataEntityKind.SERIES)
        or not any(ref.namespace is IdentityNamespace.COMICVINE for ref in profile.cross_identities)
        or not series.values.year_start
        or profile.year_start != series.values.year_start
    ):
        return None
    read = await registry.issue(source, candidate.external_id)
    detail = read.data
    if (
        read.status is not SourceStatus.OK
        or not detail
        or detail.source != source
        or detail.identity_namespace != candidate.namespace
        or detail.external_id != candidate.external_id
        or detail.series_external_id != parent.external_id
        or normalize_issue_number_text(detail.issue_number_text) != issue.values.issue_number_text
        or not _consistent(detail, issue.identities, MetadataEntityKind.ISSUE)
        or not any(ref.namespace is IdentityNamespace.COMICVINE for ref in detail.cross_identities)
        or (issue.values.store_date and detail.store_date != issue.values.store_date)
    ):
        return None
    return profile, detail


async def _prove_issue(
    registry: MetadataSourceRegistry,
    state: SeriesRefreshState,
    parent: ExternalIdentityRef,
    candidate: ExternalIdentityRef,
    *,
    new_parent: bool,
) -> tuple[SourceIssueBatch, ProviderIssueRead] | None:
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
            return None
        matches = [
            row
            for row in batch.issues
            if normalize_issue_number_text(row.issue_number_text) == issue.values.issue_number_text
        ]
        if len(matches) != 1 or matches[0].external_id != candidate.external_id:
            return None
        row = matches[0]
        if not _consistent(row, issue.identities, MetadataEntityKind.ISSUE):
            return None
        if new_parent and issue.values.store_date and row.store_date != issue.values.store_date:
            return None
        return batch, row
    return None


async def _proofs(
    registry: MetadataSourceRegistry,
    state: SeriesRefreshState,
    unknown: set[ExternalIdentityRef],
    *,
    allow_parent_links: bool = True,
) -> list[IdentityEventRequest]:
    parents = {ref.namespace: ref for ref in state.series.identities}
    issues = {ref.namespace: ref for ref in state.issues[0].identities}
    pending = {ref.namespace: ref for ref in unknown if ref.entity_kind is MetadataEntityKind.ISSUE}
    embedded_parents = {
        ref.namespace: ref for ref in unknown if ref.entity_kind is MetadataEntityKind.SERIES
    }
    requests: list[IdentityEventRequest] = []
    metron = IdentityNamespace.METRON
    gcd = IdentityNamespace.GCD
    parent = parents.get(metron) or embedded_parents.get(metron)
    candidate = pending.get(metron) or issues.get(metron)
    proof = None
    if (
        parent
        and candidate
        and allow_parent_links
        and (
            (metron not in parents and metron in pending) or (gcd in pending and gcd not in parents)
        )
    ):
        proof = await _metron_proof(registry, state, parent, candidate)

    # A crosswalk is only a lead. The native catalog must independently confirm
    # each exact issue, even when the file and the other provider both agree.
    for ns in sorted(pending, key=lambda key: (key != metron, key.value)):
        identity = pending[ns]
        linked = parents.get(ns)
        profile = None
        if linked is None:
            if not proof:
                continue
            metron_series, metron_issue = proof
            if ns is metron:
                profile = metron_series
                linked = embedded_parents[ns]
            elif ns is gcd and metron in issues and identity in metron_issue.cross_identities:
                linked = next(
                    (x for x in metron_series.cross_identities if x.namespace is gcd), None
                )
                if not linked or embedded_parents.get(ns, linked) != linked:
                    continue
            else:
                continue
        match = await _prove_issue(registry, state, linked, identity, new_parent=ns not in parents)
        if not match:
            continue
        batch, row = match
        if not _consistent(row, tuple(issues.values()), MetadataEntityKind.ISSUE):
            continue
        if ns not in parents:
            if profile is None:
                fetched = await registry.series(batch.source, linked.external_id)
                profile = fetched.data
                if (
                    fetched.status is not SourceStatus.OK
                    or not profile
                    or profile.source != batch.source
                    or profile.identity_namespace != ns
                    or profile.external_id != linked.external_id
                    or profile.year_start != state.series.values.year_start
                    or profile.title.casefold() != (state.series.values.title or "").casefold()
                    or not _consistent(profile, state.series.identities, MetadataEntityKind.SERIES)
                ):
                    continue
            requests.append(_request(batch, profile, linked, state.series.local_id))
        requests.append(_request(batch, row, identity, state.issues[0].local_id))
        issues[ns] = identity
    return requests


async def verify_embedded_issue(
    session: AsyncSession,
    series_id: int,
    issue_id: int,
    file_id: int,
    *,
    allow_parent_links: bool = True,
) -> bool:
    from pullbox.services.metadata_sync import enabled

    binding = await read_archive_metadata_binding(session, file_id, expected_issue_id=issue_id)
    if binding.metadata.series.local_id != series_id or not await enabled(session):
        return False
    registry = await _registry(session, gcd_api_enabled=get_settings().metadata_gcd_api_v2_enabled)
    await session.commit()
    target = await inspect_archive_metadata_target(binding)
    unknown = await asyncio.to_thread(_missing_ids, target)
    requests = await _proofs(
        registry, binding.metadata, unknown, allow_parent_links=allow_parent_links
    )
    if not requests:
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
        await attach_verified_identities(session, requests, require_current_ownership=True)
    await session.commit()
    return unknown.issubset(request.evidence.claim.identity for request in requests)
