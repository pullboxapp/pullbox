"""Read comparison choices without refreshing canonical series metadata."""

import asyncio
from collections.abc import Iterable
from datetime import UTC, datetime
from html import unescape
from typing import Literal

from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.publication import normalize, publication_choices
from pullbox.core.series_codes import SERIES_CODES
from pullbox.models import Series
from pullbox.models.metadata_identity import SeriesExternalIdentity as Link
from pullbox.models.metadata_identity import SeriesProviderObservation as Observation
from pullbox.providers.metadata.locg import LocgDiscovery
from pullbox.schemas.metadata_sources import (
    Comparison,
    ComparisonSource,
    LocgComparisonSource,
    ProviderSeriesRead,
    SourceCapability,
    SourceOutcome,
    SourceStatus,
)
from pullbox.schemas.publication import PublicationFacts
from pullbox.services import (
    locg_catalog_refresh,
    locg_edition_parents,
    locg_editions,
    locg_series_editor,
)
from pullbox.services.editor_observations import store_series
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_editor_origins import sign_comparison
from pullbox.services.metadata_read_cache import source_read_cache
from pullbox.services.metadata_source_notices import source_access_detail
from pullbox.services.metadata_sources import load_source_runtime
from pullbox.services.series_metadata_editor import FIELDS, _display, _validated
from pullbox.services.series_metadata_links import SOURCE_LABELS

LOCAL = {MetadataSource.COMICVINE_LOCAL, MetadataSource.GCD_LOCAL}
type Links = dict[IdentityNamespace, tuple[int, str, int]]


class _SeriesComparison(BaseModel):
    """Only the displayed facts and the evidence needed to use them again."""

    series_id: int
    source: MetadataSource
    revision: int
    cross_identities: list[ExternalIdentityRef]
    values: dict[str, str]
    publication: PublicationFacts | None = None
    uncertain_year: bool = False


def _cross_ids_match(refs: list[ExternalIdentityRef], links: Links) -> bool:
    return all(
        ref.entity_kind == MetadataEntityKind.SERIES
        and (ref.namespace not in links or links[ref.namespace][1] == ref.external_id)
        for ref in refs
    )


def retained_comparison(
    saved: dict[str, object], series_id: int, source: MetadataSource, links: Links
) -> tuple[_SeriesComparison | None, Literal["invalid", "changed", "conflict"] | None]:
    try:
        observation = _SeriesComparison.model_validate(saved)
    except ValidationError:
        # Legacy flat values cannot establish which revision was checked.
        return None, "invalid"
    if observation.revision != links[source.identity_namespace][2]:
        return None, "changed"
    if (
        observation.series_id != series_id
        or observation.source != source
        or not _cross_ids_match(observation.cross_identities, links)
    ):
        return None, "conflict"
    return observation, None


def _retained_values(
    saved: dict[str, object], series_id: int, source: MetadataSource, links: Links
) -> dict[str, str] | None:
    observation, _ = retained_comparison(saved, series_id, source, links)
    if observation is None:
        return None
    values = observation.values.copy()
    values.update(
        publication_choices(binding=values.get("binding"), publishing=values.get("archive_format"))
    )
    for field in SERIES_CODES.keys() & values.keys():
        try:
            values[field] = _display(_validated(field, values[field]))
        except ValueError:
            del values[field]
    return values


def _values(profile: ProviderSeriesRead) -> dict[str, str]:
    values = {}
    for field in FIELDS:
        value = (
            profile.keyword_choices
            if field == "keywords"
            else getattr(profile, field, profile.publication_choices.get(field))
        )
        if value in (None, ""):
            continue
        if (
            field == "description"
            and profile.identity_namespace is IdentityNamespace.GCD
            and isinstance(value, str)
        ):
            value = unescape(value)
        try:
            values[field] = _display(_validated(field, value))
        except ValueError:
            continue
    values.update(
        publication_choices(
            title=profile.title,
            label=profile.series_type,
            publication=profile.publication_type,
            dimensions=values.get("dimensions"),
            binding=values.get("binding"),
            publishing=profile.publishing_format or values.get("archive_format"),
        )
    )
    return values


def _matches(
    profile: ProviderSeriesRead, source: MetadataSource, external_id: str, links: Links
) -> bool:
    return (
        profile.source == source
        and profile.external_id == external_id
        and profile.identity_namespace == source.identity_namespace
        and _cross_ids_match(profile.cross_identities, links)
    )


async def _links(session: AsyncSession, series_id: int) -> Links:
    return (await verified_series_links(session, {series_id}))[series_id]


async def verified_series_links(session: AsyncSession, ids: set[int]) -> dict[int, Links]:
    links: dict[int, Links] = {sid: {} for sid in ids}
    rows = await session.execute(
        select(
            Link.series_id, Link.identity_namespace, Link.id, Link.external_id, Link.revision
        ).where(
            Link.series_id.in_(ids),
            Link.verification_state == IdentityVerificationState.VERIFIED,
        )
    )
    for sid, namespace, pk, external_id, rev in rows:
        links[sid][namespace] = (pk, external_id, rev)
    return links


def publication_facts(profile: ProviderSeriesRead) -> PublicationFacts:
    choices = profile.publication_choices
    binding, size = choices.get("binding"), choices.get("dimensions")
    return normalize(
        title=profile.title,
        label=profile.series_type,
        publication=profile.publication_type,
        publishing=profile.publishing_format,
        binding=binding if isinstance(binding, str) else None,
        dimensions=size if isinstance(size, str) else None,
    )


async def remember_profiles(
    session: AsyncSession,
    series_id: int,
    profiles: Iterable[tuple[ProviderSeriesRead, datetime]],
    *,
    links: Links | None = None,
) -> None:
    """Share the editor's verified, link-bound comparisons with committed refreshes."""
    for profile, checked in profiles:
        # A local catalog is read directly. It must not replace its API counterpart.
        if profile.source in LOCAL:
            continue
        if links is None:
            links = await _links(session, series_id)
        link = links.get(profile.source.identity_namespace)
        if not link or not _matches(profile, profile.source, link[1], links):
            continue
        evidence = _SeriesComparison(
            series_id=series_id,
            source=profile.source,
            revision=link[2],
            cross_identities=profile.cross_identities,
            values=_values(profile),
            publication=publication_facts(profile),
            uncertain_year=bool(profile.publication_choices.get("year_start_uncertain")),
        ).model_dump(mode="json")
        await store_series(session, link[0], link[1], evidence, checked)


async def compare_series_sources(
    session: AsyncSession,
    series_id: int,
    *,
    remote: bool,
    gcd_api_enabled: bool,
    locg: LocgDiscovery | None = None,
) -> Comparison:
    title = await session.scalar(select(Series.title).where(Series.id == series_id))
    if title is None:
        raise NotFoundError("Series", series_id)
    links = await _links(session, series_id)
    edition = (
        await locg_editions.linked_edition(session, series_id)
        if locg and IdentityNamespace.LOCG not in links
        else None
    )
    runtime = await load_source_runtime(session, gcd_api_enabled=gcd_api_enabled)
    reader = MetadataSourceRegistry(
        runtime,
        gcd_api_enabled=gcd_api_enabled,
        read_cache=source_read_cache(session),
        revalidate_reads=remote,
    )
    retained = {
        row.identity_id: (row.external_id, row.values_json, row.checked_at)
        for row in await session.scalars(
            select(Observation).where(
                Observation.identity_id.in_([pk for pk, _, _ in links.values()])
            )
        )
    }
    locg_link = links.get(IdentityNamespace.LOCG)
    parent = await locg_edition_parents.context(session, edition) if edition else None
    parent_profile = parent.cached if parent else None
    parent_notice = None
    slug = None
    if locg and locg_link:
        slug = (
            await locg_series_editor.profile_context(
                session, series_id, locg_link[1], datetime.now(UTC)
            )
        ).slug
    await session.rollback()
    rows = []
    requests = []
    comparisons = []
    can_fetch = False
    for item in sorted(runtime, key=lambda r: r.policy.priority):
        source = item.policy.source
        link = links.get(source.identity_namespace)
        if link is None or (remote and source in LOCAL):
            continue
        pk, external_id, _ = link
        access = reader.source_availability(source, SourceCapability.SERIES_DETAILS)
        can_fetch |= source not in LOCAL and access is None
        row = ComparisonSource(
            source=source, label=SOURCE_LABELS[source], status=access or SourceStatus.NOT_QUERIED
        )
        old = retained.get(pk)
        if source not in LOCAL and old and access is not SourceStatus.FEATURE_DISABLED:
            saved = _retained_values(old[1], series_id, source, links)
            if old[0] == external_id and saved is not None:
                row.values, row.checked_at = saved, old[2]
                if not access:
                    row.status = SourceStatus.OK
        cached_match = False
        # The transport cache is not bound to a link revision. It cannot
        # restore a rejected observation, even for the same external ID.
        if (
            source not in LOCAL
            and access is None
            and reader.read_cache
            and (old is None or row.checked_at is not None)
        ):
            cached = await reader.read_cache.peek_series(
                source, item.policy.cache_revision, external_id
            )
            if (
                cached
                and (row.checked_at is None or cached[0] >= row.checked_at)
                and _matches(cached[1], source, external_id, links)
            ):
                cached_match = True
                if remote and (old is None or old[2] < cached[0]):
                    comparisons.append((cached[1], cached[0]))
                row.checked_at, row.values, row.status = (
                    cached[0],
                    _values(cached[1]),
                    SourceStatus.OK,
                )
        if remote and cached_match:
            row.notice = "Using cached series details."
        elif access is None and (remote or source in LOCAL):
            requests.append((row, external_id))
        elif access:
            row.notice = source_access_detail(SourceOutcome(source=source, status=access))
        rows.append(row)

    started = datetime.now(UTC)
    lookups = asyncio.gather(
        *(reader.series(row.source, external_id) for row, external_id in requests)
    )
    experimental = None
    if locg and locg_link:
        pk, external_id, revision = locg_link
        results, experimental = await asyncio.gather(
            lookups,
            locg_series_editor.compare(
                locg,
                series_id,
                title,
                external_id,
                revision,
                retained.get(pk),
                remote=remote,
                slug=slug,
            ),
        )
    elif locg and edition and parent and parent.slug and remote:
        results, (parent_profile, parent_notice) = await asyncio.gather(
            lookups,
            locg_catalog_refresh.fetch_profile(
                locg, edition.parent_id, title, parent, cache_first=True
            ),
        )
    else:
        results = await lookups
    if await _links(session, series_id) != links:
        raise ValueError("The linked series changed. Reopen the editor to compare its sources.")
    for (row, external_id), result in zip(requests, results, strict=True):
        profile = result.data
        row.status = result.status
        if row.status is SourceStatus.OK:
            if profile is None or not _matches(profile, row.source, external_id, links):
                row.status = SourceStatus.INCOMPATIBLE_RESPONSE
                row.values, row.checked_at = {}, None
            else:
                row.values, row.checked_at = _values(profile), started
                if remote:
                    comparisons.append((profile, started))
        if row.status is not SourceStatus.OK:
            row.notice = (
                source_access_detail(
                    SourceOutcome(
                        source=row.source,
                        status=row.status,
                        retry_after_seconds=result.retry_after_seconds,
                    )
                )
                or "No values returned for this series."
            )
    await remember_profiles(session, series_id, comparisons, links=links)
    series_links = tuple((ns, key, rev) for ns, (_, key, rev) in links.items())
    for row in rows:
        sign_comparison(
            row,
            MetadataEntityKind.SERIES,
            series_id,
            links[row.source.identity_namespace][1],
            series_links=series_links,
        )
    comparison = Comparison(sources=rows, can_fetch=can_fetch)
    if edition:
        if await locg_editions.linked_edition(session, series_id) != edition:
            raise ValueError("The LOCG edition changed. Reopen the editor.")
        edition_values = locg_series_editor.choices(edition.profile) if edition.profile else {}
        if parent_profile:
            edition_values.update(
                {
                    key: _display(value)
                    for key, value in locg_edition_parents.values(parent_profile[1]).items()
                }
            )
            if remote:
                await locg_edition_parents.remember_profile(session, edition, parent_profile)
        if parent and parent.slug:
            comparison.can_fetch = True
        publication = LocgComparisonSource(
            label="LOCG",
            status=SourceStatus.OK if edition_values else SourceStatus.NOT_QUERIED,
            checked_at=parent_profile[0] if parent_profile else edition.checked,
            values=edition_values,
            notice=parent_notice,
        )
        sign_comparison(
            publication,
            MetadataEntityKind.SERIES,
            series_id,
            edition.external_id,
            series_links=(*series_links, edition.proof),
        )
        comparison.sources.append(publication)
    if experimental and locg_link:
        locg_row, facts = experimental
        if facts and locg_row.checked_at:
            await store_series(
                session,
                locg_link[0],
                locg_link[1],
                facts.model_dump(mode="json"),
                locg_row.checked_at,
            )
        sign_comparison(
            locg_row, MetadataEntityKind.SERIES, series_id, locg_link[1], series_links=series_links
        )
        comparison.sources.append(locg_row)
        comparison.can_fetch = True
    if remote:
        await session.commit()
    return comparison
