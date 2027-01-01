"""Source-aware series refresh: short read, bounded fetch, revision-checked write."""

import asyncio
import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

import structlog
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.config import get_settings
from pullbox.core.exceptions import ValidationError
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.core.metadata_scheduling import ordered_reads
from pullbox.core.operation_logging import committed_event
from pullbox.models import Issue, Series
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.series import IssueCatalogState
from pullbox.providers.metadata.locg import LocgDiscovery
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, field_domain
from pullbox.schemas.metadata_sources import (
    MetadataDomain,
    ProviderIssueRead,
    ProviderSeriesRead,
    SourceCapability,
    SourceOutcome,
    SourceStatus,
)
from pullbox.schemas.series_metadata_links import ProviderMatch
from pullbox.services import locg_catalog_refresh, locg_edition_parents, locg_series_editor
from pullbox.services.cover_files import publish_provider_cover
from pullbox.services.cover_resolver import resolve_covers_dir
from pullbox.services.gcd_edition_fallback import LOCAL_MISSES, MissingEditionEvidenceError
from pullbox.services.gcd_unnumbered import (
    edition_date_warning,
    is_gcd_unnumbered,
    numbered_edition_conflict,
    provider_edition,
    recheck_standalone_issue,
    verify_standalone_issue,
)
from pullbox.services.import_metadata_progress import refresh_existing_catalog_activity
from pullbox.services.locg_issue_linking import link_refresh_siblings
from pullbox.services.metadata_acceptance import (
    SERIES_REFRESH,
    Decision,
    accepted_fields,
    source_decision,
)
from pullbox.services.metadata_assembly import assemble_metadata, note_locg_offers
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_catalog_checkpoints import (
    CatalogCheckpoint,
    load_catalog_checkpoint,
    save_full_catalog_checkpoint,
)
from pullbox.services.metadata_catalog_crosswalks import hydrate_metron_catalog_crosswalks
from pullbox.services.metadata_catalog_review import apply_catalog_exclusions
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_entity_values import apply_series_metadata_values
from pullbox.services.metadata_identity_review import unlinked_series_ids
from pullbox.services.metadata_imprints import series_labels
from pullbox.services.metadata_issue_catalog import (
    IssueCatalogConflictError,
    SourceIssueBatch,
    apply_issue_batch,
)
from pullbox.services.metadata_locg_enrichment import (
    IssueReleaseFacts,
    LocgEnrichmentError,
    enrich_series_snapshot,
    read_issue_release_facts,
    read_series_release_facts,
)
from pullbox.services.metadata_provider_pages import remember_metron_series_page
from pullbox.services.metadata_read_cache import comparison_times, source_read_cache
from pullbox.services.metadata_refresh_snapshot import fetch_metadata_snapshot
from pullbox.services.metadata_series_adoption import (
    SeriesAdoptionError,
    SeriesCatalogCountError,
    SourceSeriesBundle,
    _validate_bundle,
    fetch_source_series_bundle,
)
from pullbox.services.metadata_series_artwork import with_representative_cover
from pullbox.services.metadata_series_refresh_state import (
    SeriesRefreshState,
    read_series_refresh_state,
)
from pullbox.services.metadata_service import MetadataService
from pullbox.services.metadata_source_notices import source_access_detail
from pullbox.services.metadata_sources import load_source_runtime
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.metron_crosslinks import (
    attach_links,
    new_links_from_claims,
    with_verified_links,
)
from pullbox.services.provider_artwork import ProviderArtworkClient, pending_provider_cover
from pullbox.services.publication_classification import record_series
from pullbox.services.series_issue_linking import (
    LibraryMember,
    SeriesIssueCheck,
    corroborated_ids,
    corroborating_members,
    library_members,
    link_existing_issues,
    project_standalone,
    standalone_link_problem,
    with_catalog_variants,
)
from pullbox.services.series_metadata_links import SOURCE_LABELS
from pullbox.services.series_sync_waits import ProviderWaitError

logger = structlog.get_logger(__name__)


class SeriesRefreshError(ValueError):
    """The refresh requires a new read or an explicit identity decision."""

    def __init__(
        self,
        message: str,
        *,
        outcomes: tuple[SourceOutcome, ...] = (),
        retry_after_seconds: int | None = None,
        previously_used: frozenset[MetadataSource] = frozenset(),
    ) -> None:
        super().__init__(message)
        self.outcomes = outcomes
        self.retry_after_seconds = retry_after_seconds
        self.notices = _series_refresh_notices(outcomes, previously_used=previously_used)


@dataclass(frozen=True)
class SeriesCatalogRefresh:
    series: Series
    created_issue_ids: tuple[int, ...]
    outcomes: tuple[SourceOutcome, ...] = ()
    notices: tuple[str, ...] = ()
    locg_linked_count: int = 0
    matches: tuple[ProviderMatch, ...] = ()
    changed_fields: frozenset[str] = frozenset()


def _series_refresh_notices(
    outcomes: tuple[SourceOutcome, ...],
    *,
    completed: frozenset[MetadataSource] = frozenset(),
    previously_used: frozenset[MetadataSource] = frozenset(),
) -> tuple[str, ...]:
    ignored = {
        SourceStatus.OK,
        SourceStatus.NOT_QUERIED,
        SourceStatus.DISABLED,
        SourceStatus.FEATURE_DISABLED,
        SourceStatus.UNSUPPORTED,
    }
    failures = [outcome for outcome in outcomes if outcome.status not in ignored]
    accounted = {source.identity_namespace for source in completed} | {
        outcome.source.identity_namespace
        for outcome in failures
        if outcome.status is not SourceStatus.UNCONFIGURED
    }
    notices = []
    for outcome in failures:
        # A local catalog and an API can serve the same verified provider ID.
        if (
            outcome.status is SourceStatus.UNCONFIGURED
            and outcome.source.identity_namespace in accounted
            and outcome.source not in previously_used
        ):
            continue
        if source_decision(outcome.status) == Decision.NEEDS_RETRIEVAL:
            action = "linked series or catalog not found; review the provider match"
        elif outcome.status is SourceStatus.INCOMPATIBLE_RESPONSE:
            action = "catalog data was inconsistent; review the issue list and retry"
        else:
            action = (
                source_access_detail(outcome)
                or "could not refresh the series; check Metadata settings"
            )
        notices.append(f"{SOURCE_LABELS[outcome.source]}: {action}.")
    return tuple(notices)


def _previous_sources(state: SeriesRefreshState) -> frozenset[MetadataSource]:
    baseline = state.series.baseline
    sources = {item.source for item in state.checkpoints}
    if baseline:
        sources.update(origin.source for origin in baseline.origins if origin.source is not None)
    return frozenset(sources)


@asynccontextmanager
async def source_series_refresh_transaction(
    session: AsyncSession,
    series_id: int,
    *,
    locg: LocgDiscovery | None = None,
    stepwise: bool = False,
) -> AsyncIterator[SeriesCatalogRefresh]:
    """Serialize the response before commit, then refresh artwork outside the write."""
    if session.new or session.dirty or session.deleted:
        raise SeriesRefreshError("Finish pending library changes before refreshing metadata.")
    covers = await resolve_covers_dir(session)
    try:
        result = await refresh_series_catalog_from_sources(
            session,
            series_id,
            defer_unverified=True,
            link_metron_ids=True,
            locg=locg,
            stepwise=stepwise,
        )
        cover_url = result.series.cover_url
        # Synchronous API clients still consume plain notices rather than job status.
        yield replace(result, notices=result.notices + _unverified_notices(result.matches))
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    await refresh_existing_catalog_activity(session, series_id)
    if cover_url:
        await refresh_series_artwork(session, series_id, cover_url, covers)


async def refresh_series_artwork(
    session: AsyncSession, series_id: int, url: str, covers: Path
) -> None:
    """Best-effort optional cache work after the caller commits metadata."""
    from pullbox.services.library_artwork import active_queue

    try:
        if queue := active_queue(session.bind):
            await queue.queue_series_cover(series_id)
            return
        await _refresh_artwork(session, series_id, url, covers)
    except (LookupError, OSError, SQLAlchemyError) as exc:
        logger.warning(
            "metadata_series_artwork_refresh_failed",
            series_id=series_id,
            error_type=type(exc).__name__,
        )


async def _refresh_artwork(session: AsyncSession, series_id: int, url: str, covers: Path) -> None:
    destination = covers / str(series_id) / "series.jpg"
    async with (
        ProviderArtworkClient() as client,
        pending_provider_cover(client, url, destination) as pending,
    ):
        if pending is None:
            return
        async with session.begin():
            # A different refresh/delete may have won while the image downloaded.
            current = await session.scalar(
                select(Series)
                .where(Series.id == series_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if current is not None and current.cover_url == url:
                await asyncio.to_thread(publish_provider_cover, pending, destination)
                current.cover_path = f"/api/v1/series/{series_id}/cover"


async def refresh_series_from_sources(
    session: AsyncSession,
    series_id: int,
    *,
    registry: MetadataSourceRegistry | None = None,
    replace_managed: bool = True,
) -> Series:
    """Refresh metadata through the canonical writer, preserving the public result."""
    result = await refresh_series_catalog_from_sources(
        session, series_id, registry=registry, replace_managed=replace_managed
    )
    return result.series


async def refresh_series_catalog_from_sources(
    session: AsyncSession,
    series_id: int,
    *,
    registry: MetadataSourceRegistry | None = None,
    replace_managed: bool = True,
    defer_unverified: bool = False,
    link_metron_ids: bool = False,
    locg: LocgDiscovery | None = None,
    stepwise: bool = False,
    locg_cache_only: bool = False,
    cache_first: bool = False,
    only_providers: frozenset[str] | None = None,
    catalog_waits: dict[str, ProviderWaitError] | None = None,
) -> SeriesCatalogRefresh:
    """Release only a clean read transaction; leave the atomic write to the caller.

    No library/archive files are modified. The caller owns response construction,
    commit, and post-commit cover work. Never call from a pending edit transaction.
    """
    if session.new or session.dirty or session.deleted:
        raise SeriesRefreshError("Finish pending library changes before refreshing metadata.")
    try:
        before = await read_series_refresh_state(session, series_id)
        excluded = frozenset(await unlinked_series_ids(session, series_id))
        release_facts = await read_series_release_facts(
            session, before.series.identities, now=datetime.now(UTC), members=before.issues
        )
        issue_release_facts = await read_issue_release_facts(session, before, release_facts)
        if only_providers is not None and "locg" not in only_providers:
            locg = None
        standalone = before.series.edition if locg else None
        parent_id = locg_catalog_refresh.linked_series(locg, before)
        locg_profile = (
            await locg_series_editor.profile_context(
                session, series_id, parent_id, datetime.now(UTC)
            )
            if parent_id
            else locg_series_editor.ProfileContext()
        )
        edition_only = standalone is not None and (
            not before.series.identities or only_providers == frozenset({"locg"})
        )
        if standalone:
            locg_profile = await locg_edition_parents.context(session, standalone)
        if not before.series.identities and not standalone:
            raise SeriesRefreshError(
                "This series needs a verified metadata identity before refresh. Review its match."
            )
        if registry is None:
            enabled = get_settings().metadata_gcd_api_v2_enabled
            runtime = await load_source_runtime(session, gcd_api_enabled=enabled)
            registry = MetadataSourceRegistry(
                runtime,
                gcd_api_enabled=enabled,
                read_cache=source_read_cache(session),
                revalidate_reads=not cache_first,
                total_timeout=60,
            )
        else:
            registry = MetadataSourceRegistry(
                list(registry.runtime.values()),
                factories=registry.factories,
                gcd_api_enabled=registry.gcd_api_enabled,
                read_cache=registry.read_cache,
                revalidate_reads=not cache_first,
                per_source_timeout=registry.per_source_timeout,
                total_timeout=registry.total_timeout,
                concurrency=registry.concurrency,
            )
        await session.rollback()
        # Return a catalog checkpoint before contacting other providers. Each
        # continuation re-reads the library and only the final step can write.
        # Gap-only scheduled reads need a fresh incremental catalog boundary for
        # other providers, but must reuse LOCG pages and profiles independently.
        locg_cache_first = cache_first or not replace_managed
        prepared = (
            await locg_catalog_refresh.read_catalog(
                locg,
                before,
                stepwise=True,
                cache_first=locg_cache_first,
                cache_only=locg_cache_only,
                waits=catalog_waits,
            )
            if stepwise and locg
            else None
        )
        # The final page may have just replaced yesterday's cached publication dates.
        members = []
        if defer_unverified:
            members = await corroborating_members(
                session, series_id, await library_members(session, series_id)
            )
            await session.rollback()
        now = datetime.now(UTC)
        async with asyncio.timeout(120) as budget:
            fetched = await fetch_metadata_snapshot(
                registry,
                MetadataEntityKind.SERIES,
                before.series.identities,
                now=now,
                requested_fields=SERIES_REFRESH,
                only_sources=(
                    frozenset(
                        s.value for s in registry.runtime if s.identity_namespace in only_providers
                    )
                    if only_providers is not None
                    else None
                ),
                excluded_crosslinks=excluded,
                cache_first=cache_first,
                current=before.series.values,
                previous=before.series.baseline,
                overrides=before.series.overrides,
                replace_managed=replace_managed,
            )
            profiles = {
                item.source: item
                for item in fetched.candidates
                if isinstance(item, ProviderSeriesRead)
            }
            failed = {
                item.source: item
                for item in fetched.outcomes
                if item.status not in {SourceStatus.OK, SourceStatus.NOT_QUERIED}
            }
            bundles, unavailable = await _catalogs(
                registry, before, profiles, failed, members, only_providers=only_providers
            )
            local_failure = failed.get(MetadataSource.GCD_LOCAL)
            api_failure = failed.get(MetadataSource.GCD_API_V2)
            if (
                local_failure
                and local_failure.status in LOCAL_MISSES
                and (
                    any(b.series.source is MetadataSource.GCD_API_V2 for b in bundles)
                    or (
                        catalog_waits is not None
                        and api_failure
                        and ProviderWaitError.from_source(api_failure)
                    )
                )
            ):
                failed.pop(MetadataSource.GCD_LOCAL)
                profiles.pop(MetadataSource.GCD_LOCAL, None)
            older_gcd = _older_gcd_fallback(before, bundles, failed)
            if older_gcd:
                # Do not apply a stale profile, use it to link issues, or advance its checkpoint.
                profiles.pop(MetadataSource.GCD_LOCAL, None)
                bundles = tuple(
                    b for b in bundles if b.series.source is not MetadataSource.GCD_LOCAL
                )
                if not bundles:
                    unavailable = SeriesRefreshError(
                        older_gcd[1],
                        outcomes=tuple(failed.values()),
                        previously_used=_previous_sources(before),
                    )
            # Catalog fallbacks may have obtained a new profile after the first fetch.
            if excluded:
                bundles = tuple(
                    replace(
                        bundle,
                        series=bundle.series.model_copy(
                            update={
                                "cross_identities": [
                                    r for r in bundle.series.cross_identities if r not in excluded
                                ]
                            }
                        ),
                    )
                    for bundle in bundles
                )
            if catalog_waits is not None:
                complete = {bundle.series.identity_namespace for bundle in bundles}
                for source, outcome in tuple(failed.items()):
                    wait = ProviderWaitError.from_source(outcome)
                    if not wait:
                        continue
                    # A successful local/API fallback already verified this catalog.
                    if source.identity_namespace not in complete:
                        catalog_waits[source.value] = wait
                    del failed[source]
            if unavailable and not edition_only and not (prepared and prepared[0]):
                if (
                    catalog_waits
                    and not (prepared and prepared[1])
                    and not _series_refresh_notices(tuple(failed.values()))
                ):
                    raise max(catalog_waits.values(), key=lambda wait: wait.seconds)
                if not locg_catalog_refresh.linked_series(locg, before):
                    raise unavailable
            independent = frozenset(
                identifier
                for bundle in bundles
                if bundle.series.source is MetadataSource.METRON_API
                for identifier in corroborated_ids(members, bundle)
            )
            bundles = await hydrate_metron_catalog_crosswalks(
                registry,
                before,
                bundles,
                independently_matched=independent,
                defer_unverified=defer_unverified,
            )
            profiles.update((item.series.source, item.series) for item in bundles)
            profile = profiles.get(MetadataSource.METRON_API)
            if (
                profile is not None
                and not profile.image_url
                and not any(item.series.source is profile.source for item in bundles)
            ):
                page = await registry.issues(profile.source, profile.external_id)
                if page.status is SourceStatus.OK and page.data is not None:
                    profiles[profile.source] = with_representative_cover(profile, page.data.results)
        # An operator accepted a different printing as an identity only.
        # Do not replace the library years with dates from that GCD edition.
        if len(before.issues) == 1 and before.issues[0].gcd_edition:
            profiles = {
                source: item.model_copy(update={"year_start": None, "year_end": None})
                if source.identity_namespace is IdentityNamespace.GCD
                else item
                for source, item in profiles.items()
            }
        field_offers: dict[str, dict[str, int]] = {}
        snapshot = assemble_metadata(
            MetadataEntityKind.SERIES,
            before.series.identities,
            list(profiles.values()),
            before.policies,
            now=now,
            current=before.series.values,
            previous=before.series.baseline,
            overrides=before.series.overrides,
            replace_managed=replace_managed,
            verified_edition_parent=before.series.edition is not None,
            fields=SERIES_REFRESH,
            publisher_names=before.publisher_names,
            offers=field_offers,
        )
        # Optional lookups may spend only the remaining interactive fetch budget.
        # A timeout here must not discard a complete primary catalog.
        supplemental, notice = prepared or (None, None)
        parent_profile = None
        try:
            async with asyncio.timeout_at(budget.when()):
                if prepared is None:
                    supplemental, notice = await locg_catalog_refresh.read_catalog(
                        locg, before, cache_first=locg_cache_first, cache_only=locg_cache_only
                    )
                if standalone and locg and locg_profile.slug:
                    parent_profile, notice = await locg_catalog_refresh.fetch_profile(
                        locg,
                        standalone.parent_id,
                        before.series.values.title or "",
                        locg_profile,
                        cache_only=locg_cache_only,
                        cache_first=locg_cache_first,
                        waits=catalog_waits,
                    )
                elif supplemental and locg and not notice:
                    supplemental, notice = await locg_catalog_refresh.read_profile(
                        locg,
                        supplemental,
                        snapshot,
                        context=locg_profile,
                        cache_only=locg_cache_only,
                        policies=before.policies if replace_managed else (),
                        cache_first=locg_cache_first,
                        waits=catalog_waits,
                    )
        except TimeoutError:
            notice = "LOCG metadata check timed out. Try again later."
        if unavailable and not supplemental and not edition_only:
            if notice:
                raise SeriesRefreshError(
                    notice, outcomes=unavailable.outcomes, previously_used=_previous_sources(before)
                )
            raise unavailable
        async with metadata_write_scope(session):
            # Source policy writers never take entity locks. Lock policies first,
            # followed by the same parent-first graph order as identity writers.
            await session.execute(
                select(MetadataSourceConfig)
                .order_by(MetadataSourceConfig.source)
                .with_for_update(read=True)
            )
            await session.execute(select(Series.id).where(Series.id == series_id).with_for_update())
            await session.execute(
                select(Issue.id)
                .where(Issue.series_id == series_id)
                .order_by(Issue.id)
                .with_for_update()
            )
            current = await read_series_refresh_state(session, series_id)
            if current != before:
                raise SeriesRefreshError(
                    "Library metadata, identities or source settings changed. Retry the refresh."
                )
            if (
                older_gcd
                and await load_catalog_checkpoint(session, series_id, MetadataSource.GCD_API_V2)
                != older_gcd[0]
            ):
                raise SeriesRefreshError(
                    "The previous GCD API catalog no longer matches this series. "
                    "Check the GCD link and settings before refreshing."
                )
            rechecked_facts = await read_series_release_facts(
                session,
                current.series.identities,
                now=datetime.now(UTC),
                lock=True,
                members=current.issues,
            )
            if rechecked_facts != release_facts:
                raise SeriesRefreshError(
                    "Cached release facts changed or expired during refresh. Retry the refresh."
                )
            rechecked_issues = await read_issue_release_facts(session, current, rechecked_facts)
            if rechecked_issues != issue_release_facts:
                raise SeriesRefreshError(
                    "Cached release issue matches changed during refresh. Retry the refresh."
                )
            snapshot = enrich_series_snapshot(snapshot, rechecked_facts, now=now)
            original = await library_members(session, series_id) if members else []
            if members and await corroborating_members(session, series_id, original) != members:
                raise SeriesRefreshError("Issue matching evidence changed. Retry the refresh.")
            locg_linked: set[int] = set()
            locg_excluded: frozenset[int] = frozenset()
            linked_before = locg_catalog_refresh.linked_issue_count(current) if supplemental else 0
            if supplemental and linked_before < len(current.issues):
                # Evaluate the library as it was before this refresh supplies any dates.
                locg_linked, locg_excluded = await link_refresh_siblings(
                    session, series_id, supplemental.selection, now
                )
                if locg_linked:
                    current = await read_series_refresh_state(session, series_id)
                elif not linked_before:
                    notice = locg_catalog_refresh.NEEDS_MATCH
                    if unavailable:
                        raise SeriesRefreshError(notice)
                    supplemental = None
            if supplemental:
                snapshot = supplemental.supplement_series(
                    snapshot, current.policies if replace_managed else ()
                )
            elif standalone and parent_profile:
                await locg_edition_parents.remember_profile(session, standalone, parent_profile)
                snapshot = locg_edition_parents.supplement_series(
                    snapshot, parent_profile, current.policies if replace_managed else ()
                )
            if snapshot.values.publisher and (
                snapshot.values.publisher != current.series.values.publisher
                or snapshot.values.imprint != current.series.values.imprint
            ):
                owner, imprint = await series_labels(
                    session,
                    snapshot.values.publisher,
                    snapshot.values.imprint,
                    current_id=await session.scalar(
                        select(Series.publisher_id).where(Series.id == series_id)
                    ),
                    allow_split=False,
                )
                if snapshot.values.imprint == current.series.values.imprint:
                    imprint = snapshot.values.imprint
                snapshot = snapshot.model_copy(
                    update={
                        "values": snapshot.values.model_copy(
                            update={"publisher": owner.name, "imprint": imprint}
                        )
                    }
                )
            if profile:
                await remember_metron_series_page(session, series_id, profile)
            if link_metron_ids and profile and profile.cross_identities:
                additions = new_links_from_claims(
                    profile.cross_identities, MetadataEntityKind.SERIES, current.series.claims
                )
                if additions:
                    await attach_links(
                        session,
                        additions,
                        hashlib.sha256(profile.model_dump_json().encode()).hexdigest(),
                        series_id,
                        profile.external_id,
                    )
                    snapshot = with_verified_links(snapshot, additions)
                    current = await read_series_refresh_state(session, series_id)
            anchored_links: set[MetadataSource] = set()
            if members:
                for bundle in bundles:
                    if not corroborated_ids(members, bundle):
                        continue
                    summary, _ = await link_existing_issues(
                        session, series_id, SeriesIssueCheck(original, bundle)
                    )
                    if summary.linked:
                        if only_providers is not None:
                            anchored_links.add(bundle.series.source)
                        # A verified Comic Vine link also updates Issue.comicvine_id.
                        # The next provider must see our own writes under these locks.
                        original = await library_members(session, series_id)
                        current = await read_series_refresh_state(session, series_id)
                    # An unanchored catalog must not add new issues if its apparent
                    # matches failed the writer's identity or ownership checks.
                    if (
                        not bundle.series.cross_identities
                        and any(m.identities for m in current.issues)
                        and not any(
                            ref.namespace is bundle.series.identity_namespace
                            for m in current.issues
                            for ref in m.identities
                        )
                    ):
                        raise SeriesRefreshError(
                            "Review the provider issue matches before refreshing this series."
                        )
            projected = next((b for b in bundles if b.uses_library_number), None)
            if projected and not any(
                ref.namespace is IdentityNamespace.GCD
                and ref.external_id == projected.issues[0].external_id
                for ref in current.issues[0].identities
            ):
                # A prior unlink or another owner may have vetoed the proposed link.
                raise SeriesRefreshError(
                    f"{_unnumbered_label(projected.issues[0])} Open #1 and choose Link provider "
                    "to review the existing match."
                )
            deferred: list[ProviderMatch] = []
            locg_offer = supplemental.profile if supplemental else parent_profile
            if locg_offer:
                note_locg_offers(
                    field_offers,
                    MetadataEntityKind.SERIES,
                    locg_series_editor.profile_values(locg_offer[1]),
                    current.policies,
                )
            result = await _apply(
                session,
                current,
                bundles,
                snapshot,
                now,
                replace_managed=replace_managed,
                release_facts=tuple(
                    fact
                    for fact in rechecked_issues
                    if only_providers is None
                    or "locg" in only_providers
                    or fact.origin.match_kind != "locg_primary"
                ),
                deferred_matches=deferred if defer_unverified else None,
                link_metron_ids=link_metron_ids,
                supplemental=supplemental,
                locg_excluded=locg_excluded,
                anchored_links=frozenset(anchored_links),
                field_offers=field_offers,
            )
            await record_series(
                session,
                series_id,
                profiles.values(),
                reviewed_gcd=bool(len(before.issues) == 1 and before.issues[0].gcd_edition),
            )
            from pullbox.services.series_editor_sources import remember_profiles

            checked = (
                await comparison_times(session, registry, profiles.values(), now)
                if cache_first
                else {}
            )
            await remember_profiles(
                session, series_id, ((p, checked.get(p.source, now)) for p in profiles.values())
            )
            # Another catalog in this same write must not turn a standalone into a run.
            if projected:
                try:
                    await recheck_standalone_issue(
                        session, registry, series_id, before.issues[0].local_id, projected.issues[0]
                    )
                except ValueError as exc:
                    raise SeriesRefreshError(
                        f"{_unnumbered_label(projected.issues[0])} {exc}"
                    ) from exc
            # The next refresh still needs to check these IDs, even if the provider
            # reports no new changes since this catalog read.
            partial = {row.source for row in deferred}
            for bundle in bundles:
                if bundle.catalog_started_at is None or bundle.series.source in partial:
                    continue
                checkpoint = next(
                    (item for item in current.checkpoints if item.source is bundle.series.source),
                    None,
                )
                identity_revision = next(
                    revision
                    for ref, _, revision in current.series.claims
                    if ref.namespace is bundle.series.identity_namespace
                    and ref.external_id == bundle.series.external_id
                )
                await save_full_catalog_checkpoint(
                    session,
                    result.series.id,
                    source=bundle.series.source,
                    source_revision=bundle.source_revision,
                    identity_revision=identity_revision,
                    external_id=bundle.series.external_id,
                    started_at=bundle.catalog_started_at,
                    source_updated_at=bundle.series.source_updated_at,
                    expected_revision=checkpoint.revision if checkpoint else 0,
                )
            await session.flush()
        outcomes = tuple(failed.values())
        notices = _series_refresh_notices(
            outcomes,
            completed=frozenset(bundle.series.source for bundle in bundles),
            previously_used=_previous_sources(before),
        )
        if notice:
            notices += (notice,)
        if older_gcd:
            notices += (older_gcd[1],)
        committed_event(
            session,
            logger,
            "metadata_series_source_refreshed",
            outcome="partial"
            if notices or result.notices or deferred or result.matches
            else "completed",
            series_id=series_id,
            sources=[source.value for source in profiles]
            + (["locg"] if locg_offer or supplemental else []),
            catalog_count=result.series.issue_count,
        )
        return replace(
            result,
            outcomes=outcomes,
            notices=notices + result.notices,
            matches=(*deferred, *result.matches),
            locg_linked_count=len(locg_linked),
        )
    except SeriesRefreshError:
        raise
    except IssueCatalogConflictError as exc:
        raise SeriesRefreshError(str(exc)) from exc
    except LocgEnrichmentError as exc:
        raise SeriesRefreshError(str(exc)) from exc
    except (ValueError, IntegrityError, ValidationError) as exc:
        raise SeriesRefreshError(
            "Metadata could not be refreshed safely. Review the series match "
            "or retry after source settings are corrected."
        ) from exc
    except TimeoutError as exc:
        raise SeriesRefreshError(
            "Metadata refresh timed out. No library metadata was changed; retry later.",
            retry_after_seconds=300,
        ) from exc


def _older_gcd_fallback(
    state: SeriesRefreshState,
    bundles: tuple[SourceSeriesBundle, ...],
    failed: dict[MetadataSource, SourceOutcome],
) -> tuple[CatalogCheckpoint, str] | None:
    """An older offline subset cannot prove a deletion during a temporary API outage."""
    api = MetadataSource.GCD_API_V2
    outage = failed.get(api)
    if not outage or outage.status not in {
        SourceStatus.TIMEOUT,
        SourceStatus.RATE_LIMITED,
        SourceStatus.UNAVAILABLE,
    }:
        return None
    local = next((b for b in bundles if b.series.source is MetadataSource.GCD_LOCAL), None)
    if not local or not local.issues or local.excluded_issues or state.catalog_exclusions:
        return None
    prior = next((c for c in state.checkpoints if c.source is api), None)
    validated = local.series.source_updated_at
    if (
        not prior
        or prior.external_id != local.series.external_id
        or not validated
        or validated >= prior.full_synced_at
    ):
        return None
    known = {
        ref.external_id: member.values.issue_number_text
        for member in state.issues
        for ref in member.identities
        if ref.namespace is IdentityNamespace.GCD
    }
    offered = {row.external_id: row.issue_number_text for row in local.issues}
    if not offered.items() < known.items():
        return None
    missing = [number for key, number in known.items() if key not in offered]
    logger.info(
        "metadata_series_older_local_catalog_skipped",
        series_id=state.series.local_id,
        source=local.series.source.value,
        reason=outage.status.value,
        verified_count=len(known),
        local_count=len(offered),
        missing_count=len(missing),
    )
    sample = ", ".join(f"#{number}" for number in missing[:5])
    if len(missing) > 5:
        sample += f" and {len(missing) - 5} more"
    return prior, (
        f"GCD Local: skipped an older catalog missing {sample}. Existing GCD links were kept. "
        "Retry when the GCD API is available or update GCD Local in Metadata settings."
    )


def _unverified_notices(rows: tuple[ProviderMatch, ...]) -> tuple[str, ...]:
    return tuple(
        f"Issue #{row.number} was not linked to "
        f"{'LOCG' if row.source == 'locg' else SOURCE_LABELS[row.source]} "
        f"issue ID {row.external_id}. Open the issue and choose Link provider to compare them."
        for row in rows
    )


def _unnumbered_label(row: ProviderIssueRead) -> str:
    return f"{SOURCE_LABELS[row.source]} lists issue ID {row.external_id} as unnumbered [nn]."


async def _standalone_catalog(
    registry: MetadataSourceRegistry,
    state: SeriesRefreshState,
    bundle: SourceSeriesBundle,
    members: list[LibraryMember],
) -> SourceSeriesBundle:
    """Project a verified match or an independently corroborated singleton for linking."""
    row = next((item for item in bundle.issues if is_gcd_unnumbered(item)), None)
    if (
        row is None
        and len(bundle.issues) == bundle.catalog_total == len(state.issues) == 1
        and not bundle.excluded_issues
    ):
        member_state = state.issues[0]
        candidate = bundle.issues[0]
        if member_state.gcd_edition:
            row = candidate
        elif numbered_edition_conflict(state, candidate) and not any(
            ref.namespace is IdentityNamespace.GCD for ref in member_state.identities
        ):
            warning = edition_date_warning(
                state.series.values.year_start,
                member_state.values.store_date,
                bundle.series.year_start,
                candidate,
            )
            raise SeriesRefreshError(
                f"{SOURCE_LABELS[candidate.source]} issue ID {candidate.external_id}. {warning}"
            )
    if row is None:
        return bundle
    identity = ExternalIdentityRef(IdentityNamespace.GCD, MetadataEntityKind.ISSUE, row.external_id)
    label = (
        _unnumbered_label(row)
        if is_gcd_unnumbered(row)
        else f"{SOURCE_LABELS[row.source]} issue ID {row.external_id}."
    )
    if (
        bundle.catalog_total != 1
        or len(bundle.issues) != 1
        or bundle.excluded_issues
        or len(state.issues) != 1
        or state.issues[0].values.issue_number_text != "1"
        or row.series_external_id != bundle.series.external_id
    ):
        raise SeriesRefreshError(
            f"{label} Review the series link. This match requires #1 to be the only issue "
            "in the library series and the linked GCD series to have just one base issue."
        )
    member = state.issues[0].values
    if identity not in state.issues[0].identities:
        linked = next(
            (
                ref.external_id
                for ref in state.issues[0].identities
                if ref.namespace is IdentityNamespace.GCD
            ),
            None,
        )
        if linked:
            raise SeriesRefreshError(
                f"{label} Library #1 is linked to GCD issue {linked} instead. "
                "Review the GCD series link and use Link provider on the correct edition. "
                "No issue link was replaced."
            )
        year = state.series.values.year_start
        gcd_year = bundle.series.year_start
        warning = edition_date_warning(year, member.store_date, gcd_year, row)
        if (
            year
            and gcd_year
            and year != gcd_year
            and member.store_date
            and row.source is MetadataSource.GCD_API_V2
            and not (row.store_date or row.gcd_store_date_partial or row.gcd_store_date_unverified)
        ):
            # Old API caches lost partial dates. The local comparison can explain
            # the discrepancy, but must never authorize automatic linking.
            facts = await provider_edition(registry, row)
            if facts and facts.year == gcd_year:
                warning = edition_date_warning(year, member.store_date, gcd_year, facts)
        if warning:
            raise SeriesRefreshError(f"{label} {warning}")
        reason = await standalone_link_problem(registry, state, bundle)
        if members and reason is None:
            projected = project_standalone(bundle)
            if corroborated_ids(members, projected):
                return projected
            reason = "The cover date, alternate number or barcode does not match."
        source = SOURCE_LABELS[row.source]
        if row.gcd_store_date_unverified:
            missing = ""
        elif row.gcd_store_date_partial:
            missing = (
                f"{source} supplied only a partial Store date ({row.gcd_store_date_partial}). "
            )
        elif not member.store_date and not row.store_date:
            missing = f"Neither {source} nor your library has a Store date. "
        elif not row.store_date:
            missing = f"{source} supplied no Store date. "
        elif not member.store_date:
            missing = "Library #1 has no Store date. "
        else:
            missing = ""
        if not reason:
            reason = "This refresh requires an existing verified GCD issue link."
        raise SeriesRefreshError(
            f"{label} {missing}{reason} Open #1 and choose Link provider to review the edition."
        )
    try:
        await verify_standalone_issue(
            registry,
            row,
            member.issue_number_text,
            state.series.values.year_start,
            store_date=member.store_date,
            witnesses=state.issues[0].witnesses,
            approved=state.issues[0].gcd_edition,
            parent=bundle.series,
        )
    except MissingEditionEvidenceError:
        raise
    except ValueError as exc:
        raise SeriesRefreshError(f"{label} {exc}") from exc
    return project_standalone(bundle) if is_gcd_unnumbered(row) else bundle


async def _catalogs(
    registry: MetadataSourceRegistry,
    state: SeriesRefreshState,
    profiles: dict[MetadataSource, ProviderSeriesRead],
    failed: dict[MetadataSource, SourceOutcome],
    members: list[LibraryMember],
    *,
    only_providers: frozenset[str] | None = None,
) -> tuple[tuple[SourceSeriesBundle, ...], SeriesRefreshError | None]:
    known = {item.namespace: item.external_id for item in state.series.identities}
    inconsistent_counts = False
    catalog_namespaces = {
        identity.namespace for issue in state.issues for identity in issue.identities
    }
    bundles: list[SourceSeriesBundle] = []
    uncorroborated: set[MetadataSource] = set()
    sources = sorted(
        registry.runtime,
        key=lambda source: (
            registry.runtime[source].policy.domain_priorities.get(
                MetadataDomain.ISSUES, registry.runtime[source].policy.priority
            ),
            source.value,
        ),
    )

    async def load(source: MetadataSource) -> SourceSeriesBundle | None:
        nonlocal inconsistent_counts
        if only_providers is not None and source.identity_namespace not in only_providers:
            return None
        if (
            source in failed
            or source.identity_namespace not in known
            or registry._unavailable(source, capability=SourceCapability.ISSUE_LIST)
        ):
            if source in failed:
                logger.info(
                    "metadata_series_catalog_unavailable",
                    series_id=state.series.local_id,
                    source=source.value,
                    status=failed[source].status.value,
                )
            return None
        try:
            profile = profiles.get(source)
            needs_anchor = False
            if catalog_namespaces and source.identity_namespace not in catalog_namespaces:
                # Descriptive fields may already be complete. Catalog eligibility
                # still needs the linked source's independently verified parent.
                if profile is None:
                    fetched = await registry.series(source, known[source.identity_namespace])
                    if fetched.status is not SourceStatus.OK or fetched.data is None:
                        raise SeriesAdoptionError(
                            "The linked series identity could not be checked.",
                            status=fetched.status,
                            retry_after_seconds=fetched.retry_after_seconds,
                        )
                    profile = profiles[source] = fetched.data
                if not any(
                    identity in state.series.identities for identity in profile.cross_identities
                ):
                    if not profile.cross_identities:
                        uncorroborated.add(source)
                    if not members or profile.cross_identities:
                        return None
                    needs_anchor = True
            bundle = await fetch_source_series_bundle(
                registry,
                source,
                known[source.identity_namespace],
                source_revision=registry.runtime[source].policy.revision,
                profile=profile,
            )
            bundle = apply_catalog_exclusions(bundle, state.catalog_exclusions)
            if source.identity_namespace is IdentityNamespace.GCD:
                bundle = await _standalone_catalog(registry, state, bundle, members)
            _validate_bundle(bundle)
            if members:
                bundle = await with_catalog_variants(registry, bundle)
            if needs_anchor and not corroborated_ids(members, bundle):
                return None
            return bundle
        except MissingEditionEvidenceError as exc:
            profiles.pop(source, None)
            failed[source] = SourceOutcome(
                source=source, status=exc.status, retry_after_seconds=exc.retry_after_seconds
            )
        except SeriesCatalogCountError:
            # Changing page totals cannot establish completeness. Another eligible
            # source must still pass every catalog and identity check.
            inconsistent_counts = True
            failed[source] = SourceOutcome(source=source, status=SourceStatus.INCOMPATIBLE_RESPONSE)
            logger.info(
                "metadata_series_catalog_count_mismatch",
                series_id=state.series.local_id,
                source=source.value,
            )
        except SeriesAdoptionError as exc:
            if exc.status is None or exc.status is SourceStatus.INCOMPATIBLE_RESPONSE:
                raise SeriesRefreshError(
                    f"{SOURCE_LABELS[source]}: the issue catalog for series ID "
                    f"{known[source.identity_namespace]} changed or disagrees with this series. "
                    "Review the provider link before retrying."
                ) from exc
            logger.info(
                "metadata_series_catalog_unavailable", source=source.value, status=exc.status.value
            )
            failed[source] = SourceOutcome(
                source=source, status=exc.status, retry_after_seconds=exc.retry_after_seconds
            )
        return None

    # One complete catalog per identity. Never race a local catalog against its
    # remote fallback, even when another namespace is reading at the same time.
    async def catalog(namespace: IdentityNamespace) -> SourceSeriesBundle | None:
        for source in sources:
            if source.identity_namespace is namespace and (bundle := await load(source)):
                return bundle
        return None

    namespaces = list(
        dict.fromkeys(s.identity_namespace for s in sources if s.identity_namespace in known)
    )
    catalogs = await ordered_reads(namespaces, catalog)
    bundles = sorted(
        (item for item in catalogs if item is not None),
        key=lambda item: sources.index(item.series.source),
    )
    if bundles:
        return tuple(bundles), None
    # Only absence of a complete catalog can fall back to another source.
    # Identity conflicts and invalid bundles above still fail immediately.
    outcomes = tuple(failed.values())
    previously_used = _previous_sources(state)
    if inconsistent_counts:
        return (), SeriesRefreshError(
            "A metadata source reported inconsistent issue counts, and no configured source "
            "could supply a complete catalog. Check source availability in Metadata settings "
            "or retry later. Existing issue matches and files were kept.",
            outcomes=outcomes,
            previously_used=previously_used,
        )
    if uncorroborated:
        label = SOURCE_LABELS[min(uncorroborated, key=sources.index)]
        return (), SeriesRefreshError(
            f"{label} is linked to this series, but none of its issues has been verified. "
            "Open an issue you recognize in both catalogs. Under Metadata sources, choose "
            f"Link provider and compare the {label} issue. Confirm only if it matches, then "
            "refresh this series again. Existing issues and files were kept.",
            outcomes=outcomes,
            previously_used=previously_used,
        )
    return (), SeriesRefreshError(
        "No configured source could supply a complete issue catalog. "
        "Check source status and retry.",
        outcomes=outcomes,
        previously_used=previously_used,
    )


def _with_derived(
    snapshot: MetadataSnapshot,
    field: str,
    value: object,
    now: datetime,
    *,
    confirm_unattributed_count: bool = False,
) -> MetadataSnapshot:
    origins = {item.field: item for item in snapshot.origins}
    if getattr(snapshot.values, field) == value:
        origin = origins.get(field)
        if (
            field != "issue_count"
            or not confirm_unattributed_count
            or not origin
            or origin
            != FieldOrigin(field=field, domain=origin.domain, observed_at=origin.observed_at)
        ):
            return snapshot
    origins[field] = FieldOrigin(
        field=field,
        domain=field_domain(snapshot.entity_kind, field),
        observed_at=now,
        derivation="catalog" if field == "issue_count" else "lifecycle",
    )
    return MetadataSnapshot.model_validate(
        {
            **snapshot.model_dump(),
            "values": {**snapshot.values.model_dump(), field: value},
            "origins": tuple(origins.values()),
        }
    )


def _reconcile_year_certainty(
    series: Series, state: SeriesRefreshState, snapshot: MetadataSnapshot
) -> MetadataSnapshot:
    """A certainty describes one particular year, including after lifecycle inference."""
    previous = state.series.baseline
    prior = {item.field: item for item in previous.origins} if previous else {}
    origins = {item.field: item for item in snapshot.origins}
    updates: dict[str, int | None] = {}
    for year in ("year_start", "year_end"):
        flag = f"{year}_uncertain"
        old_year = getattr(state.series.values, year)
        if old_year == getattr(snapshot.values, year) or getattr(snapshot.values, flag) is None:
            continue
        if old_year is not None and flag in origins and origins[flag].user_override:
            updates[year] = old_year
            origins.pop(year, None)
            if year in prior:
                origins[year] = prior[year]
        elif not (
            flag in origins
            and year in origins
            and origins[flag].source is not None
            and origins[flag].observed_at == origins[year].observed_at
        ):
            updates[flag] = None
            origins.pop(flag, None)
    if not updates:
        return snapshot
    for field, value in updates.items():
        setattr(series, field, value)
    return snapshot.model_copy(
        update={
            "values": snapshot.values.model_copy(update=updates),
            "origins": tuple(origins.values()),
        }
    )


async def _apply(
    session: AsyncSession,
    state: SeriesRefreshState,
    bundles: tuple[SourceSeriesBundle, ...],
    snapshot: MetadataSnapshot,
    now: datetime,
    *,
    replace_managed: bool,
    release_facts: tuple[IssueReleaseFacts, ...] = (),
    deferred_matches: list[ProviderMatch] | None = None,
    link_metron_ids: bool = False,
    supplemental: locg_catalog_refresh.Catalog | None = None,
    locg_excluded: frozenset[int] = frozenset(),
    anchored_links: frozenset[MetadataSource] = frozenset(),
    field_offers: dict[str, dict[str, int]] | None = None,
) -> SeriesCatalogRefresh:
    series = await session.get(Series, state.series.local_id)
    assert series is not None
    await apply_series_metadata_values(session, series, snapshot.values, before=state.series.values)
    created: tuple[int, ...] = ()
    current = state
    for index, bundle in enumerate(bundles):
        if index:
            current = await read_series_refresh_state(session, series.id)
        created += await apply_issue_batch(
            session,
            current,
            SourceIssueBatch(
                bundle.series.source,
                bundle.series.external_id,
                bundle.issues,
                bundle.source_revision,
                metron_parents=tuple(bundle.series.cross_identities)
                if link_metron_ids and bundle.series.source is MetadataSource.METRON_API
                else (),
            ),
            now,
            complete=True,
            reconcile_crosswalks=True,
            preserve_issue_number=bundle.uses_library_number,
            deferred_matches=deferred_matches,
            linked_siblings=bundle.series.source in anchored_links,
            replace_managed=replace_managed,
            release_facts=release_facts,
        )
    reviews: tuple[locg_catalog_refresh.PendingMatch, ...] = ()
    if supplemental:
        if bundles:
            current = await read_series_refresh_state(session, series.id)
        additional, reviews = await locg_catalog_refresh.apply_catalog(
            session,
            series,
            current,
            supplemental,
            now,
            locg_excluded,
            replace_managed=replace_managed,
        )
        created += additional
    series.issue_count = len(state.issues) + len(created)
    # Only a fresh catalog covering the entire library can establish missing
    # provenance. apply_issue_batch has verified the parent, IDs and numbers.
    confirmed = (
        not deferred_matches
        and not state.catalog_exclusions
        and any(
            bundle.catalog_started_at is not None
            and not bundle.excluded_issues
            and bundle.catalog_total == series.issue_count
            for bundle in bundles
        )
    )
    snapshot = _with_derived(
        snapshot, "issue_count", series.issue_count, now, confirm_unattributed_count=confirmed
    )
    origins = {item.field: item for item in snapshot.origins}
    status_origin = origins.get("status")
    if (
        status_origin is not None
        and status_origin.derivation == "lifecycle"
        and not series.status_override
    ):
        await MetadataService.infer_series_status(session, series)
        snapshot = _with_derived(snapshot, "status", series.status.value, now)
        year_end_origin = origins.get("year_end")
        if year_end_origin is not None and year_end_origin.user_override:
            # Status inference also mutates year_end; its override is independent.
            series.year_end = snapshot.values.year_end
        else:
            snapshot = _with_derived(snapshot, "year_end", series.year_end, now)
    snapshot = _reconcile_year_certainty(series, state, snapshot)
    series.metadata_last_refreshed = now
    series.issue_catalog_state = IssueCatalogState.COMPLETE
    series.issue_catalog_last_synced_at = now
    series.issue_catalog_last_checked_at = now
    series.issue_catalog_error = None
    await save_metadata_baselines(
        session,
        [
            MetadataBaselineWrite(
                series.id, snapshot, state.series.baseline_revision, offers=field_offers
            )
        ],
        workflow="refresh",
    )
    return SeriesCatalogRefresh(
        series,
        created,
        changed_fields=accepted_fields(state.series, snapshot),
        matches=tuple(
            ProviderMatch(issue_id=iid, number=n, source="locg", external_id=eid)
            for iid, n, eid in reviews
        ),
    )
