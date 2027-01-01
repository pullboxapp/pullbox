"""Verify paired cover dates against the accepted library date using offline evidence."""

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.archive_metadata import ArchiveMetadataFiles
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind, MetadataSource
from pullbox.models import LibraryFile
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.providers.metadata.sources import ComicVineLocalSource
from pullbox.schemas.issue_file_metadata import FileMetadataConflict
from pullbox.schemas.metadata_snapshot import MetadataValues, field_domain
from pullbox.schemas.metadata_sources import ProviderIssueRead, SourceStatus
from pullbox.services import editor_observations, legacy_import_count
from pullbox.services.archive_metadata_binding import ArchiveMetadataTarget
from pullbox.services.archive_metadata_publication import verified_source_digest
from pullbox.services.archive_metadata_reconciliation import (
    ArchiveMetadataReconciliation,
    reconcile_archive_metadata,
)
from pullbox.services.archive_series_metadata import verified_comicvine_pair, verified_metron_pair
from pullbox.services.catalog.reader import get_catalog_reader
from pullbox.services.gcd_local_activation import active_snapshot
from pullbox.services.issue_file_metadata_review import identified_comicinfo
from pullbox.services.metadata_discovery import MetadataSourceError
from pullbox.services.metadata_read_cache import source_read_cache
from pullbox.services.metadata_sources import BoundSourcePolicy
from pullbox.services.series_metadata_propagation_preview import canonical_snapshot

# The first two reads may both be waiting for the same catalog generation to validate.
_CATALOG_SLOT_WAIT = 8.0


def _matches(
    detail: ProviderIssueRead,
    source: MetadataSource,
    links: dict[IdentityNamespace, str],
    parents: dict[IdentityNamespace, str],
    values: MetadataValues,
) -> bool:
    ns = source.identity_namespace
    try:
        number = normalize_issue_number_text(detail.issue_number_text)
    except ValueError:
        return False
    return (
        detail.source == source
        and detail.identity_namespace == ns
        and detail.external_id == links[ns]
        and detail.series_external_id == parents[ns]
        and number == values.issue_number_text
        and detail.store_date == values.store_date
        and all(
            ref.entity_kind == MetadataEntityKind.ISSUE
            and links.get(ref.namespace, ref.external_id) == ref.external_id
            for ref in detail.cross_identities
        )
    )


async def _registered_pair(
    session: AsyncSession, target: ArchiveMetadataTarget, archive: ArchiveMetadataReconciliation
) -> bool:
    """Only let an unchanged registered file borrow the issue IDs from its companion XML."""
    binding = target.binding
    state = binding.metadata
    member = state.issues[0]
    if not verified_comicvine_pair(state.series, member, archive):
        return False
    file = await session.get(LibraryFile, binding.library_file_id, populate_existing=True)
    if (
        not file
        or file.issue_id != member.local_id
        or file.library_root_id != binding.library_root_id
        or file.file_path != binding.file_path
        or not file.file_hash
    ):
        return False
    expected = file.file_hash
    await session.commit()
    return await verified_source_digest(target) == expected


async def _catalogs_agree(
    session: AsyncSession,
    gcd: BoundSourcePolicy,
    links: dict[IdentityNamespace, str],
    parents: dict[IdentityNamespace, str],
    values: MetadataValues,
    *,
    shared: bool,
    review: FileMetadataConflict | None,
) -> bool:
    """A first-of-month value alone never proves that the day is a placeholder."""
    try:
        snapshot = await active_snapshot(session)
        if not snapshot or snapshot.path != gcd.settings.database_path:
            return False
        await session.commit()
        exact_alignment = True
        printed_month = None
        for source, reader in (
            (MetadataSource.GCD_LOCAL, GcdLocalSource(snapshot)),
            (
                MetadataSource.COMICVINE_LOCAL,
                ComicVineLocalSource(get_catalog_reader(), issue_slot_wait=_CATALOG_SLOT_WAIT),
            ),
        ):
            result = await reader.issue(links[source.identity_namespace])
            if (
                result.status != SourceStatus.OK
                or not result.data
                or not _matches(result.data, source, links, parents, values)
                or not result.data.cover_date
                or not values.cover_date
            ):
                return False
            # A bare index can corroborate an already identified ComicInfo issue,
            # but borrowing an issue ID also needs at least a verified printed month.
            precision = result.data.cover_date_precision
            if precision == "month":
                printed_month = result.data.cover_date.isoformat()[:7]
                if not values.cover_date.isoformat().startswith(printed_month):
                    return False
                # A printed month can support a suggestion but cannot decide a new day.
                if result.data.cover_date != values.cover_date:
                    exact_alignment = False
                    if review is None:
                        return False
            elif result.data.cover_date != values.cover_date:
                return False
            if precision not in ("day", "month") and (shared or precision != "index"):
                return False
        if review and printed_month:
            review.recommended_source = "library"
            review.note = (
                f"Comic Vine Local confirms {values.cover_date}. GCD Local confirms "
                f"{printed_month} (month only), not a specific day. Check the day before syncing."
            )
    except (ValueError, MetadataSourceError):
        return False
    return exact_alignment


async def verified_cover_date(
    session: AsyncSession,
    target: ArchiveMetadataTarget,
    files: ArchiveMetadataFiles,
    *,
    review: FileMetadataConflict | None = None,
) -> bool:
    """Only align XML with an unchanged library date already backed by the winning source."""
    state = target.binding.metadata
    member = state.issues[0]
    values, baseline = member.values, member.baseline
    store = values.store_date
    fields = {"store_date", "cover_date"}
    if review and not review.note:
        dates = {o.value for o in review.options if o.value}
        if len(dates) > 1 and len({d[:7] for d in dates}) == 1:
            review.note = (
                "The month matches, but the days differ. A first-of-month date can be exact."
                if any(d.endswith("-01") for d in dates)
                else "The month matches, but the days differ. Check the printed Cover date."
            )
            if store and store.isoformat() in dates:
                review.note += f" {store} is also the Store date."
    if (
        not store
        or not values.cover_date
        or not baseline
        or baseline.values.cover_date != values.cover_date
        or baseline.values.store_date != store
        or fields.intersection(member.overrides)
        or any(o.field in fields and o.user_override for o in baseline.origins)
    ):
        return False
    # A managed Store date still blocks automatic repair, not read-only comparison.
    managed_fields = {
        o.field
        for o in baseline.origins
        if o.field in fields and (o.provider_managed or o.copied_from or o.embedded_documents)
    }
    if managed_fields and (not review or "cover_date" in managed_fields):
        return False
    archive = await asyncio.to_thread(reconcile_archive_metadata, files, story_baseline=baseline)
    ci, mi = archive.comicinfo, archive.metroninfo
    cv_ids = {
        r.identity for r in ci.evidence if r.identity.namespace == IdentityNamespace.COMICVINE
    }
    cv_issue = next(
        (r for r in member.identities if r.namespace == IdentityNamespace.COMICVINE), None
    )
    if (
        (mi.issue.store_date != store and (not review or mi.issue.store_date is not None))
        or not cv_ids.intersection(state.series.identities)
        or not cv_issue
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
    # Use the leading source for each namespace. Never skip a higher-priority
    # source or substitute a local catalog for an API selected above it.
    leading: dict[IdentityNamespace, BoundSourcePolicy] = {}
    for policy in ordered:
        leading.setdefault(policy.identity_namespace, policy)
    pair = list(leading.values())[:2]
    if {p.source for p in pair} == {MetadataSource.GCD_LOCAL, MetadataSource.COMICVINE_LOCAL}:
        shared = cv_issue not in cv_ids
        automatic = (
            not managed_fields
            and mi.issue.store_date == store
            and values.cover_date.day != 1
            and ci.issue.cover_date == values.cover_date
            and mi.issue.cover_date == values.cover_date.replace(day=1)
        )
        compare = (
            review is not None
            and ci.issue.cover_date == values.cover_date
            and mi.issue.cover_date is not None
            and mi.issue.cover_date.replace(day=1) == values.cover_date.replace(day=1)
        )
        return (
            (automatic or compare)
            and not any(p.configuration_status for p in pair)
            and any(
                item.identity.namespace == IdentityNamespace.GCD
                and item.identity in member.identities
                for item in mi.evidence
            )
            and (
                await _registered_pair(session, target, archive)
                if shared
                else identified_comicinfo(
                    state, archive, canonical_snapshot(member, MetadataEntityKind.ISSUE)
                )
            )
            and await _catalogs_agree(
                session,
                leading[IdentityNamespace.GCD],
                links,
                parents,
                values,
                shared=shared,
                review=review if compare else None,
            )
            and automatic
        )
    if managed_fields or mi.issue.store_date != store:
        return False
    first = store.replace(day=1)
    if (
        store.day == 1
        or values.cover_date not in (store, first)
        or ci.issue.cover_date != store
        or mi.issue.cover_date != first
        or not verified_metron_pair(state.series.identities, member.identities, archive)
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
        if not expected or await verified_source_digest(target) != expected:
            return False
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
            try:
                result = await ComicVineLocalSource(
                    get_catalog_reader(), issue_slot_wait=_CATALOG_SLOT_WAIT
                ).issue(links[ns])
            except MetadataSourceError:
                # Keep the conflict for review; a lower-priority source cannot replace this proof.
                if review is not None:
                    review.note = (
                        f"{review.note} Comic Vine Local could not verify the Cover date. "
                        "Check the local catalog in Metadata settings or review the dates."
                    ).strip()
                return False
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
        if (
            not _matches(detail, source, links, parents, values)
            or detail.cover_date != (first if ns == IdentityNamespace.METRON else store)
            or (
                ns == IdentityNamespace.METRON
                and cv_issue not in cv_ids
                and cv_issue not in detail.cross_identities
            )
        ):
            return False
        confirmed[ns] = detail
    return len(confirmed) == 2 and next(iter(confirmed.values())).cover_date == values.cover_date
