"""Compare verified arc details without loading or adopting provider chapters."""

import asyncio
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.models.story_arc import StoryArc, StoryArcLifecycle
from pullbox.schemas.metadata_sources import (
    Comparison,
    ComparisonSource,
    MetadataDomain,
    ProviderStoryArcRead,
    SourceCapability,
    SourceOutcome,
    SourceStatus,
)
from pullbox.services import editor_observations as observations
from pullbox.services.metadata_arc_baselines import verified_arc_identities
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_editor_origins import sign_comparison
from pullbox.services.metadata_read_cache import source_read_cache
from pullbox.services.metadata_source_notices import source_access_detail
from pullbox.services.metadata_sources import load_source_runtime, read_source_policies
from pullbox.services.series_metadata_links import SOURCE_LABELS
from pullbox.services.story_arc_metadata_editor import FIELDS
from pullbox.services.story_arc_service import StoryArcConflictError


async def compare_arc_sources(
    session: AsyncSession,
    arc_id: int,
    *,
    remote: bool,
    gcd_api_enabled: bool,
    refresh_profiles: list[ProviderStoryArcRead] | None = None,
) -> Comparison:
    include_local = refresh_profiles is not None
    active_revision = select(StoryArc.revision).where(
        StoryArc.id == arc_id, StoryArc.lifecycle == StoryArcLifecycle.ACTIVE
    )
    revision = await session.scalar(active_revision)
    if revision is None:
        raise StoryArcConflictError("This Story Arc is no longer available for editing.")
    identities = await verified_arc_identities(session, arc_id)
    bindings = await observations.arc_bindings(session, arc_id)
    retained = (
        {}
        if include_local
        else await observations.retained(session, bindings, ProviderStoryArcRead)
    )
    links = {ref.namespace: ref.external_id for ref in identities}
    reader = MetadataSourceRegistry(
        await load_source_runtime(session, gcd_api_enabled=gcd_api_enabled),
        gcd_api_enabled=gcd_api_enabled,
        read_cache=source_read_cache(session),
        revalidate_reads=remote,
    )
    await session.rollback()
    available = {
        source: registration.capabilities
        for source, registration in reader.factories.items()
        if source.identity_namespace in links
        and SourceCapability.STORY_ARC_DETAILS in registration.capabilities
    }
    local = {source for source, caps in available.items() if SourceCapability.OFFLINE in caps}

    def matches(profile: ProviderStoryArcRead, source: MetadataSource) -> bool:
        return (
            profile.source == source
            and profile.identity_namespace == source.identity_namespace
            and profile.external_id == links[source.identity_namespace]
            and all(
                ref.entity_kind == MetadataEntityKind.STORY_ARC
                and links.get(ref.namespace, ref.external_id) == ref.external_id
                for ref in profile.cross_identities
            )
        )

    started = datetime.now(UTC)
    fetched: list[tuple[ProviderStoryArcRead, datetime]] = []

    async def compare(source: MetadataSource) -> ComparisonSource:
        external_id = links[source.identity_namespace]
        row = ComparisonSource(
            source=source, label=SOURCE_LABELS[source], status=SourceStatus.NOT_QUERIED
        )
        unavailable = reader.source_availability(source, SourceCapability.STORY_ARC_DETAILS)
        retry = None
        if unavailable:
            row.status = unavailable
        elif remote or source in local:
            if (
                remote
                and not include_local
                and source not in local
                and reader.read_cache
                and (source not in retained or retained[source] is not None)
            ):
                saved = await reader.read_cache.peek_story_arc(
                    source, reader.runtime[source].policy.cache_revision, external_id
                )
                previous = retained.get(source)
                if (
                    saved
                    and (not previous or saved[0] >= previous[0])
                    and matches(saved[1], source)
                ):
                    row.values = _values(saved[1])
                    row.status, row.checked_at, row.notice = (
                        SourceStatus.OK,
                        saved[0],
                        "Using cached Story Arc details.",
                    )
                    fetched.append((saved[1], saved[0]))
                    sign_comparison(row, MetadataEntityKind.STORY_ARC, arc_id, external_id)
                    return row
            result = await reader.story_arc(source, external_id)
            row.status = result.status
            retry = result.retry_after_seconds
            if result.status == SourceStatus.OK:
                if result.data is not None and matches(result.data, source):
                    row.values = _values(result.data)
                    row.checked_at = started
                    if refresh_profiles is not None:
                        refresh_profiles.append(result.data)
                    if source not in local:
                        fetched.append((result.data, started))
                else:
                    row.status = SourceStatus.INCOMPATIBLE_RESPONSE
        if (
            source not in local
            and not include_local
            and (row.status == SourceStatus.NOT_QUERIED or row.status in observations.TRANSIENT)
        ):
            last = retained.get(source)
            if reader.read_cache and (last is not None or source not in retained):
                cached = await reader.read_cache.peek_story_arc(
                    source, reader.runtime[source].policy.cache_revision, external_id
                )
                if cached and (not last or cached[0] > last[0]):
                    last = cached
            if last and matches(last[1], source):
                row.checked_at = last[0]
                row.values = _values(last[1])
                if row.status == SourceStatus.NOT_QUERIED:
                    row.status = SourceStatus.OK
        if row.status not in {SourceStatus.OK, SourceStatus.NOT_QUERIED}:
            row.notice = (
                source_access_detail(
                    SourceOutcome(source=source, status=row.status, retry_after_seconds=retry)
                )
                or "No values returned for this Story Arc."
            )
            if row.checked_at:
                row.notice += " Showing the last successful comparison."
        sign_comparison(row, MetadataEntityKind.STORY_ARC, arc_id, external_id)
        return row

    sources = [
        source
        for source in reader.ordered_sources(domain=MetadataDomain.STORY_ARCS)
        if source in available and (include_local or not (remote and source in local))
    ]
    rows = await asyncio.gather(*(compare(source) for source in sources))
    current_revision = await session.scalar(active_revision)
    if (
        current_revision != revision
        or identities != await verified_arc_identities(session, arc_id)
        or bindings != await observations.arc_bindings(session, arc_id)
    ):
        raise StoryArcConflictError("This Story Arc changed. Reopen the editor before comparing.")
    if fetched:
        revisions = {p.source: p.revision for p in await read_source_policies(session)}
        for profile, checked in fetched:
            if revisions.get(profile.source) != reader.runtime[profile.source].policy.revision:
                raise StoryArcConflictError(
                    "Metadata settings changed. Reopen the editor to compare."
                )
            await observations.remember(session, bindings, profile, checked)
    return Comparison(
        sources=list(rows),
        can_fetch=any(
            source not in local
            and reader.source_availability(source, SourceCapability.STORY_ARC_DETAILS) is None
            for source in sources
        ),
    )


def _values(profile: ProviderStoryArcRead) -> dict[str, str]:
    return {key: value for key in FIELDS if (value := getattr(profile, key))}
