"""Prove one specific paired cover-date difference using offline evidence only."""

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.archive_metadata import ArchiveMetadataFiles
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind, MetadataSource
from pullbox.providers.metadata.sources import ComicVineLocalSource
from pullbox.schemas.metadata_snapshot import field_domain
from pullbox.schemas.metadata_sources import ProviderIssueRead, SourceStatus
from pullbox.services import editor_observations, legacy_import_count
from pullbox.services.archive_metadata_binding import ArchiveMetadataTarget
from pullbox.services.archive_metadata_publication import _digest, _file_work
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.services.archive_series_metadata import verified_metron_pair
from pullbox.services.catalog.reader import get_catalog_reader
from pullbox.services.metadata_read_cache import source_read_cache


async def verified_cover_date(
    session: AsyncSession, target: ArchiveMetadataTarget, files: ArchiveMetadataFiles
) -> bool:
    """Only align XML with an unchanged library date already backed by the winning source."""
    state = target.binding.metadata
    member = state.issues[0]
    values, baseline = member.values, member.baseline
    store = values.store_date
    fields = {"store_date", "cover_date"}
    if (
        not store
        or store.day == 1
        or values.cover_date not in (store, store.replace(day=1))
        or not baseline
        or baseline.values.cover_date != values.cover_date
        or baseline.values.store_date != store
        or fields.intersection(member.overrides)
        or any(
            o.field in fields
            and (o.user_override or o.provider_managed or o.copied_from or o.embedded_documents)
            for o in baseline.origins
        )
    ):
        return False
    archive = await asyncio.to_thread(reconcile_archive_metadata, files, story_baseline=baseline)
    ci, mi = archive.comicinfo, archive.metroninfo
    first = store.replace(day=1)
    cv_ids = {
        r.identity for r in ci.evidence if r.identity.namespace == IdentityNamespace.COMICVINE
    }
    cv_issue = next(
        (r for r in member.identities if r.namespace == IdentityNamespace.COMICVINE), None
    )
    if (
        ci.issue.cover_date != store
        or mi.issue.cover_date != first
        or mi.issue.store_date != store
        or not verified_metron_pair(state.series.identities, member.identities, archive)
        or not cv_ids.intersection(state.series.identities)
        or not cv_issue
    ):
        return False
    # A provisional import may have only a volume marker. The companion issue ID,
    # original bytes and provider crosswalk must independently agree.
    if cv_issue not in cv_ids:
        if (
            any(r.entity_kind == MetadataEntityKind.ISSUE for r in cv_ids)
            or not any(row.identity == cv_issue for row in mi.evidence)
            or ci.issue.issue_number_text != values.issue_number_text
            or mi.issue.issue_number_text != values.issue_number_text
        ):
            return False
        expected = await legacy_import_count.legacy_import_digest(session, target)
        await session.commit()
        if (
            not expected
            or await _file_work(lambda stop: _digest(target.path, target.fingerprint, stop))
            != expected
        ):
            return False
    links = {r.namespace: r.external_id for r in member.identities}
    parents = {r.namespace: r.external_id for r in state.series.identities}
    domain = field_domain(MetadataEntityKind.ISSUE, "cover_date")
    ordered = sorted(
        (
            p
            for p in state.policies
            if p.enabled and p.identity_namespace in links.keys() & parents.keys()
        ),
        key=lambda p: (p.domain_priorities.get(domain, p.priority), p.source.value),
    )
    bindings = await editor_observations.issue_bindings(
        session, member.local_id, state.series.local_id
    )
    retained = await editor_observations.retained(session, bindings, ProviderIssueRead)
    await session.commit()
    cache = source_read_cache(session)
    confirmed: dict[IdentityNamespace, ProviderIssueRead] = {}
    for policy in ordered:
        source, ns = policy.source, policy.identity_namespace
        if ns in confirmed:
            continue
        if ns not in {IdentityNamespace.COMICVINE, IdentityNamespace.METRON}:
            # Never skip a higher-ranked third provider to pick a winner.
            if not confirmed:
                return False
            continue
        if source == MetadataSource.COMICVINE_LOCAL:
            result = await ComicVineLocalSource(get_catalog_reader()).issue(links[ns])
            detail = result.data if result.status == SourceStatus.OK else None
        else:
            last = retained.get(source)
            if last is None and source in retained:
                return False
            cached = (
                await cache.peek_issue(source, policy.cache_revision, links[ns]) if cache else None
            )
            if cached and (not last or cached[0] > last[0]):
                last = cached
            detail = last[1] if last else None
        if not detail:
            continue
        try:
            number = normalize_issue_number_text(detail.issue_number_text)
        except ValueError:
            return False
        if (
            detail.source != source
            or detail.identity_namespace != ns
            or detail.external_id != links[ns]
            or detail.series_external_id != parents[ns]
            or number != values.issue_number_text
            or detail.store_date != store
            or detail.cover_date != (first if ns == IdentityNamespace.METRON else store)
            or (
                ns == IdentityNamespace.METRON
                and cv_issue not in cv_ids
                and cv_issue not in detail.cross_identities
            )
            or any(
                ref.entity_kind != MetadataEntityKind.ISSUE
                or links.get(ref.namespace, ref.external_id) != ref.external_id
                for ref in detail.cross_identities
            )
        ):
            return False
        confirmed[ns] = detail
    return len(confirmed) == 2 and next(iter(confirmed.values())).cover_date == values.cover_date
