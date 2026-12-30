"""Present local metadata without changing claims, tracking types or file contents."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import select

from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind
from pullbox.core.metadata_identity_state import IdentityVerificationState as State
from pullbox.core.publication import publication_label
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.metadata_sources import MetadataDomain
from pullbox.services import locg_editions
from pullbox.services.issue_reference_pages import verified_pages
from pullbox.services.metadata_assembly import FieldPriority
from pullbox.services.metadata_baselines import (
    MetadataBaselineConflictError,
    load_metadata_baselines,
)
from pullbox.services.metadata_provider_pages import result_page
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.publication_classification import PublicationTarget, classifications
from pullbox.services.series_metadata_links import series_link_identities

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models import Issue, Series
    from pullbox.schemas.metadata_sources import SourcePolicyRead
    from pullbox.schemas.publication import PublicationFacts
    from pullbox.services.metadata_assembly import FieldRank


@dataclass(frozen=True)
class ProviderPage:
    label: str
    url: str


@dataclass(frozen=True)
class DetailMetadata:
    provider: ProviderPage | None
    publication: tuple[str, ...]


def publication_labels(facts: PublicationFacts) -> tuple[str, ...]:
    """Use the editor's resolved values, not the separate legacy tracking classifications."""
    values = (
        facts.publication_type,
        facts.publishing_format,
        *facts.edition_types,
        facts.binding,
        facts.issue_designation,
    )
    labels = [publication_label(value) for value in values if value]
    if facts.volume_number is not None:
        labels.append(
            f"{publication_label(facts.volume_designation or 'volume')} {facts.volume_number}"
        )
    return tuple(dict.fromkeys(labels))


def _metron_fallback(
    pages: dict[IdentityNamespace, tuple[str, str]],
    policies: list[SourcePolicyRead],
    external_id: str,
    *,
    issue: bool,
) -> None:
    # Only explicit navigation may resolve a missing slug, never a page render.
    if IdentityNamespace.METRON in pages or not re.fullmatch(r"[1-9][0-9]{0,17}", external_id):
        return
    if not any(p.enabled and p.identity_namespace is IdentityNamespace.METRON for p in policies):
        return
    if url := result_page(
        "issue" if issue else "series", IdentityNamespace.METRON, external_id, None
    ):
        pages[IdentityNamespace.METRON] = (external_id, url)


async def _issue_pages(
    session: AsyncSession, issue: Issue, policies: list[SourcePolicyRead]
) -> tuple[dict[IdentityNamespace, tuple[str, str]], bool]:
    claims = list(
        await session.scalars(
            select(IssueExternalIdentity).where(IssueExternalIdentity.issue_id == issue.id)
        )
    )
    missing = {
        c.identity_namespace
        for c in claims
        if c.verification_state is State.VERIFIED and not c.resource_url
    }
    parent = None
    edition = None
    if IdentityNamespace.METRON in missing:
        parent = await session.scalar(
            select(SeriesExternalIdentity.external_id).where(
                SeriesExternalIdentity.series_id == issue.series_id,
                SeriesExternalIdentity.identity_namespace == IdentityNamespace.METRON,
                SeriesExternalIdentity.verification_state == State.VERIFIED,
            )
        )
    if IdentityNamespace.LOCG in missing:
        edition = (await locg_editions.target(session, issue.series_id)).edition
    links = await verified_pages(session, claims, tuple(policies), parent, edition)
    pages = {link.namespace: (link.external_id, link.url) for link in links.get(issue.id, ())}
    for claim in claims:
        if (
            claim.verification_state is State.VERIFIED
            and claim.identity_namespace is IdentityNamespace.METRON
        ):
            _metron_fallback(pages, policies, claim.external_id, issue=True)
    return pages, bool(claims)


def _page(
    priority: FieldPriority,
    pages: dict[IdentityNamespace, tuple[str, str]],
    preferred: IdentityNamespace | None,
    series: Series,
    issue: Issue | None,
    *,
    legacy: bool,
) -> ProviderPage | None:
    def rank(ns: IdentityNamespace) -> FieldRank:
        if ns is IdentityNamespace.LOCG:
            return priority.rank("locg", MetadataDomain.CORE)
        return min(
            priority.rank(src, MetadataDomain.CORE)
            for src in priority.registered
            if src.identity_namespace is ns
        )

    record = issue or series
    # Pre-registry Comic Vine links are usable only on records without modern claims.
    if legacy and record.comicvine_id:
        key = str(record.comicvine_id)
        if url := result_page(
            "issue" if issue else "series", IdentityNamespace.COMICVINE, key, None
        ):
            pages[IdentityNamespace.COMICVINE] = (key, url)
    if not pages:
        return None
    selected = preferred if preferred in pages else min(pages, key=rank)
    key, url = pages[selected]
    if selected is IdentityNamespace.COMICVINE and record.comicvine_url:
        prefix = "4000" if issue else "4050"
        if re.fullmatch(
            rf"https://comicvine\.gamespot\.com/[A-Za-z0-9_-]+/{prefix}-{key}/?",
            record.comicvine_url,
        ):
            url = record.comicvine_url
    labels = {
        IdentityNamespace.COMICVINE: "ComicVine",
        IdentityNamespace.METRON: "Metron",
        IdentityNamespace.GCD: "GCD",
        IdentityNamespace.LOCG: "LOCG",
    }
    return ProviderPage(labels[selected], url)


async def load_detail_metadata(
    session: AsyncSession, series: Series, issue: Issue | None = None
) -> DetailMetadata:
    try:
        return await _resolve(session, series, issue)
    except MetadataBaselineConflictError:
        # Never replace a potentially protected blank with a tracking-type guess.
        structlog.get_logger(__name__).warning(
            "detail_metadata_invalid_baseline",
            series_id=series.id,
            issue_id=issue.id if issue else None,
        )
        return DetailMetadata(None, ())


async def _resolve(session: AsyncSession, series: Series, issue: Issue | None) -> DetailMetadata:
    policies = await read_source_policies(session)
    priority = FieldPriority(policies)
    preferred = None
    values = {}
    if issue:
        pages, has_claims = await _issue_pages(session, issue, policies)
        values = await load_metadata_baselines(session, MetadataEntityKind.ISSUE, {issue.id})
        if saved := values.get(issue.id):
            for ref in saved.snapshot.identities:
                if (
                    ref.namespace == saved.snapshot.primary_provider
                    and ref.namespace in pages
                    and pages[ref.namespace][0] == ref.external_id
                ):
                    preferred = ref.namespace
    else:
        identities, _ = await series_link_identities(
            session, series.id, policies, include_page_urls=True
        )
        pages = {
            i.namespace: (i.external_id, i.page_url)
            for i in identities
            if i.state is State.VERIFIED and i.page_url
        }
        for link in identities:
            if link.state is State.VERIFIED and link.namespace is IdentityNamespace.METRON:
                _metron_fallback(pages, policies, link.external_id, issue=False)
        has_claims = bool(identities)

    target = PublicationTarget(
        series.id,
        series.series_type,
        series.binding,
        issue.id if issue else None,
        issue.issue_type if issue else None,
    )
    (facts,) = await classifications(
        session, [target], editor=True, issue_values=values, priority=priority
    )
    return DetailMetadata(
        _page(priority, pages, preferred, series, issue, legacy=not has_claims),
        publication_labels(facts),
    )
