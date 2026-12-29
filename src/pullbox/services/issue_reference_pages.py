"""Project verified issue identities into public page links, not API endpoints."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from sqlalchemy import bindparam, update

from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.schemas.metadata_issue_links import ProviderIssueLink
from pullbox.schemas.metadata_sources import MetadataDomain
from pullbox.services.metadata_read_cache import cached_metron_issue_pages

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.schemas.metadata_snapshot import MetadataSnapshot
    from pullbox.schemas.metadata_sources import ProviderIssueRead, SourcePolicyRead
    from pullbox.services.locg_editions import Edition
    from pullbox.services.metadata_series_refresh_state import RefreshEntityState


async def remember_metron_pages(
    session: AsyncSession, matches: Iterable[tuple[int, ProviderIssueRead]]
) -> None:
    """Retain the slug from an exact match. Metron issue IDs alone are not public URLs."""
    values = []
    for local, row in matches:
        if (
            row.source is not MetadataSource.METRON_API
            or row.identity_namespace is not IdentityNamespace.METRON
        ):
            continue
        url = ProviderIssueLink.page(row.identity_namespace, row.external_id, row.resource_url)
        if url and len(url) <= 1000:
            values.append({"local": local, "external": row.external_id, "page": url})
    if not values:
        return
    table = IssueExternalIdentity.metadata.tables[IssueExternalIdentity.__tablename__]
    await session.execute(
        update(table)
        .where(
            table.c.issue_id == bindparam("local"),
            table.c.external_id == bindparam("external"),
            table.c.identity_namespace == IdentityNamespace.METRON,
            table.c.verification_state == IdentityVerificationState.VERIFIED,
            table.c.resource_url.is_(None) | (table.c.resource_url != bindparam("page")),
        )
        .values(resource_url=bindparam("page")),
        values,
    )


async def issue_pages(
    session: AsyncSession,
    parent: RefreshEntityState,
    claims: list[IssueExternalIdentity],
    policies: tuple[SourcePolicyRead, ...],
) -> dict[int, tuple[ProviderIssueLink, ...]]:
    metron = next(
        (i.external_id for i in parent.identities if i.namespace is IdentityNamespace.METRON), None
    )
    return await verified_pages(session, claims, policies, metron, parent.edition)


async def verified_pages(
    session: AsyncSession,
    claims: list[IssueExternalIdentity],
    policies: tuple[SourcePolicyRead, ...],
    metron: str | None,
    edition: Edition | None,
) -> dict[int, tuple[ProviderIssueLink, ...]]:
    """Build the same links for display and synchronization without running a refresh."""
    verified = [c for c in claims if c.verification_state is IdentityVerificationState.VERIFIED]
    ranks: dict[IdentityNamespace, int] = {}
    cached: dict[str, str] = {}
    for policy in policies:
        ns = policy.identity_namespace
        if policy.enabled:
            priority = policy.domain_priorities.get(MetadataDomain.ISSUES, policy.priority)
            ranks[ns] = min(priority, ranks.get(ns, priority))
        if metron and policy.source is MetadataSource.METRON_API:
            cached = await cached_metron_issue_pages(
                session,
                policy.cache_revision,
                metron,
                {
                    c.external_id
                    for c in verified
                    if c.identity_namespace == ns and not c.resource_url
                },
            )
    pages: dict[int, list[ProviderIssueLink]] = {}
    for claim in verified:
        ns, key = claim.identity_namespace, claim.external_id
        address = claim.resource_url
        if ns is IdentityNamespace.LOCG and edition and edition.issue_id == claim.issue_id:
            address = edition.url
        if ns is IdentityNamespace.METRON and not address:
            address = cached.get(key)
        if url := ProviderIssueLink.page(ns, key, address):
            pages.setdefault(claim.issue_id, []).append(
                ProviderIssueLink(namespace=ns, external_id=key, url=url)
            )
    return {
        key: tuple(sorted(rows, key=lambda r: (ranks.get(r.namespace, 100000), r.namespace)))
        for key, rows in pages.items()
    }


def with_reference_pages(
    member: RefreshEntityState,
    snapshot: MetadataSnapshot,
    choice: IdentityNamespace | Literal["auto"] | None = None,
) -> MetadataSnapshot:
    pages = member.provider_links
    preferred = snapshot.primary_provider if choice is None else choice
    custom = any(row.primary for row in snapshot.values.web_links or ())
    if preferred == "auto":
        preferred = None
    if preferred and (custom or not any(p.namespace == preferred for p in pages)):
        if choice:
            raise ValueError("Choose one available primary reference link.")
        preferred = None
    primary = preferred or (pages[0].namespace if pages else None)
    return snapshot.model_copy(
        update={
            "primary_provider": preferred,
            "reference_pages": tuple(
                p.model_copy(update={"primary": not custom and p.namespace == primary})
                for p in pages
            ),
        }
    )
