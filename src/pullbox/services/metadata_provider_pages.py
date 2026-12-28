"""Build public provider pages from identities, never from arbitrary search URLs."""

import re
from typing import Literal

from sqlalchemy import Text, cast, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState as State
from pullbox.models import Issue
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    SeriesExternalIdentity,
    SeriesProviderObservation,
)
from pullbox.models.whats_new import WhatsNewReleaseCache
from pullbox.schemas.metadata_issue_links import ProviderIssueLink
from pullbox.schemas.metadata_sources import ProviderSeriesRead, SourcePolicyRead
from pullbox.services.locg_cache import release_rows
from pullbox.services.metadata_read_cache import source_read_cache
from pullbox.services.metadata_sources import read_source_policies

_METRON_SERIES = "https://metron.cloud/series/"
type PageKind = Literal["series", "issue", "story_arc"]


def _public_page(prefix: str, address: object) -> str | None:
    if isinstance(address, str) and re.fullmatch(
        re.escape(prefix) + r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,999}/?", address
    ):
        return address
    return None


def metron_page(kind: PageKind, address: str | None) -> str | None:
    path = "arc" if kind == "story_arc" else kind
    return _public_page(f"https://metron.cloud/{path}/", address)


def result_page(
    kind: PageKind, provider: IdentityNamespace, key: str, address: str | None
) -> str | None:
    """A display link is not a provider claim. List responses can omit Metron slugs."""
    if not re.fullmatch(r"[1-9][0-9]{0,254}", key):
        return None
    if provider is IdentityNamespace.METRON:
        return metron_page(kind, address) or f"/api/v1/metadata/metron/{kind}/{key}/page"
    if provider not in (IdentityNamespace.COMICVINE, IdentityNamespace.GCD):
        return None
    if kind == "issue":
        return ProviderIssueLink.page(provider, key, None)
    if provider is IdentityNamespace.GCD:
        return f"https://www.comics.org/{kind}/{key}/"
    path = "volume/4050" if kind == "series" else "story-arc/4045"
    return f"https://comicvine.gamespot.com/{path}-{key}/"


async def remember_metron_series_page(
    session: AsyncSession, series_id: int, profile: ProviderSeriesRead
) -> None:
    """Keep the public slug on the exact verified match beyond the detail cache lifetime."""
    if (
        profile.source is not MetadataSource.METRON_API
        or profile.identity_namespace is not IdentityNamespace.METRON
        or not (page := _public_page(_METRON_SERIES, profile.resource_url))
        or len(page) > 1000
    ):
        return
    link = SeriesExternalIdentity
    await session.execute(
        update(link)
        .where(
            link.series_id == series_id,
            link.identity_namespace == IdentityNamespace.METRON,
            link.external_id == profile.external_id,
            link.verification_state == State.VERIFIED,
            link.resource_url.is_distinct_from(page),
        )
        .values(resource_url=page)
    )


async def _locg_page(session: AsyncSession, key: str, address: str | None) -> str | None:
    prefix = f"https://leagueofcomicgeeks.com/comics/series/{key}/"
    if page := _public_page(prefix, address):
        return page
    # Older links have only the ID. Use the nested series, never the release's issue URL.
    payloads = await session.scalars(
        select(WhatsNewReleaseCache.payload)
        .where(cast(WhatsNewReleaseCache.payload, Text).contains(prefix))
        .order_by(WhatsNewReleaseCache.fetched_at.desc())
        .limit(3)
    )
    pages = {
        page
        for payload in payloads
        for row in release_rows(payload)
        if isinstance(series := row.get("series"), dict)
        and str(series.get("locg_series_id")) == key
        and str(row.get("locg_series_id", key)) == key
        and (page := _public_page(prefix, series.get("locg_url")))
    }
    if pages or address:
        return pages.pop() if len(pages) == 1 else None
    return await _legacy_locg_page(session, key, prefix)


async def _legacy_locg_page(session: AsyncSession, key: str, prefix: str) -> str | None:
    """Recover a display-only slug from a verified issue and its confirmed LOCG parent."""
    from pullbox.services.locg_series_editor import SeriesFacts

    series = SeriesExternalIdentity
    issue = IssueExternalIdentity
    observation = SeriesProviderObservation
    row = (
        await session.execute(
            select(
                series.series_id,
                series.revision,
                observation.values_json,
                Issue.issue_number_text,
                issue.external_id,
                issue.resource_url,
            )
            .select_from(series)
            .join(observation, observation.identity_id == series.id)
            .join(Issue, Issue.series_id == series.series_id)
            .join(issue, issue.issue_id == Issue.id)
            .where(
                series.identity_namespace == IdentityNamespace.LOCG,
                series.external_id == key,
                series.verification_state == State.VERIFIED,
                observation.external_id == key,
                issue.identity_namespace == IdentityNamespace.LOCG,
                issue.verification_state == State.VERIFIED,
                issue.resource_url.is_not(None),
            )
            .order_by(Issue.issue_number, Issue.id)
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return None
    try:
        facts = SeriesFacts.model_validate(row.values_json)
    except ValueError:
        return None
    if (
        facts.series_id != row.series_id
        or facts.revision != row.revision
        or str(facts.hit.id) != key
        or not row.issue_number_text
    ):
        return None
    page = ProviderIssueLink.page(IdentityNamespace.LOCG, row.external_id, row.resource_url)
    if not page:
        return None
    # Never use a library rename, a variant suffix or an issue URL as the series destination.
    title = facts.hit.title.lower().replace("'", "").replace("\u2019", "")
    slug = re.sub("[^a-z0-9]+", "-", title).strip("-")
    if not slug or page.rstrip("/").rsplit("/", 1)[-1] != f"{slug}-{row.issue_number_text.lower()}":
        return None
    return prefix + slug


async def provider_page(
    session: AsyncSession,
    kind: Literal["series", "story_arc"],
    provider: str,
    key: str,
    state: State | None,
    address: str | None,
    *,
    policies: list[SourcePolicyRead] | None = None,
) -> str | None:
    if state is not State.VERIFIED or not re.fullmatch(r"[1-9][0-9]{0,254}", key):
        return None
    if provider in ("comicvine", "gcd"):
        return result_page(kind, IdentityNamespace(provider), key, address)
    if provider == "locg" and kind == "series":
        return await _locg_page(session, key, address)
    if provider != "metron":
        return None

    prefix = _METRON_SERIES if kind == "series" else "https://metron.cloud/arc/"
    if page := _public_page(prefix, address):
        return page
    cache = source_read_cache(session)
    if cache is None:
        return None
    if policies is None:
        policies = await read_source_policies(session)
    source = MetadataSource.METRON_API
    revision = next((p.cache_revision for p in policies if p.source is source), None)
    if revision is None:
        return None
    cached = (
        await cache.peek_series(source, revision, key)
        if kind == "series"
        else await cache.peek_story_arc(source, revision, key)
    )
    return _public_page(prefix, cached[1].resource_url) if cached else None
