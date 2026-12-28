"""Verified provider identities and public pages only. Never resolve a link upstream."""

from collections import defaultdict
from itertools import batched

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models.issue import Issue
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.metadata_issue_links import ProviderIssueLink
from pullbox.services.locg_edition_parents import parent_slugs
from pullbox.services.locg_editions import linked_editions
from pullbox.services.metadata_provider_pages import provider_page
from pullbox.services.metadata_read_cache import cached_issue_details
from pullbox.services.metadata_sources import read_source_policies

type Links = dict[int, dict[str, str]]


async def provider_rows(
    session: AsyncSession, series_ids: set[int], issue_ids: set[int], fields: set[str]
) -> tuple[Links, Links]:
    parents: Links = defaultdict(dict)
    issues: Links = defaultdict(dict)
    policies = (
        await read_source_policies(session)
        if fields & {"issue_metron_url", "series_metron_url"}
        else []
    )
    revision = next(
        (p.cache_revision for p in policies if p.source == MetadataSource.METRON_API), None
    )
    locg = IdentityNamespace.LOCG
    for batch in batched(series_ids, 400):
        claims = await session.scalars(
            select(SeriesExternalIdentity).where(
                SeriesExternalIdentity.series_id.in_(batch),
                SeriesExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
            )
        )
        for claim in claims:
            ns = claim.identity_namespace
            key = f"series_{ns.value}"
            data = parents[claim.series_id]
            data[key + "_id"] = claim.external_id
            if key + "_url" in fields and (
                url := await provider_page(
                    session,
                    "series",
                    ns.value,
                    claim.external_id,
                    claim.verification_state,
                    claim.resource_url,
                    policies=policies,
                )
            ):
                data[key + "_url"] = url
        if not fields & {"series_locg_id", "series_locg_url", "issue_locg_url"}:
            continue
        # Only standalone editions can have a verified parent without a series claim.
        editions = await linked_editions(session, batch)
        slugs = (
            await parent_slugs(session, list(editions.values()))
            if "series_locg_url" in fields
            else {}
        )
        for sid, edition in editions.items():
            parents[sid]["series_locg_id"] = edition.parent_id
            if slug := slugs.get(edition.identity_id):
                parents[sid]["series_locg_url"] = (
                    f"https://leagueofcomicgeeks.com/comics/series/{edition.parent_id}/{slug}"
                )
            if page := ProviderIssueLink.page(locg, edition.external_id, edition.url):
                issues[edition.issue_id]["issue_locg_url"] = page
    for issue_batch in batched(issue_ids, 400):
        rows = await session.execute(
            select(IssueExternalIdentity, Issue.series_id)
            .join(Issue)
            .where(
                IssueExternalIdentity.issue_id.in_(issue_batch),
                IssueExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
            )
        )
        missing: dict[str, tuple[int, str]] = {}
        for link, sid in rows:
            ns = link.identity_namespace
            key = f"issue_{ns.value}"
            data = issues[link.issue_id]
            data[key + "_id"] = link.external_id
            if key + "_url" not in fields:
                continue
            if page := ProviderIssueLink.page(ns, link.external_id, link.resource_url):
                data[key + "_url"] = page
            elif (
                ns == IdentityNamespace.METRON
                and not link.resource_url
                and (parent := parents[sid].get("series_metron_id"))
            ):
                missing[link.external_id] = (link.issue_id, parent)
        if missing and revision is not None:
            async for row in cached_issue_details(
                session, MetadataSource.METRON_API, revision, set(missing)
            ):
                iid, parent = missing[row.external_id]
                if parent == row.series_external_id and (
                    page := ProviderIssueLink.page(
                        IdentityNamespace.METRON, row.external_id, row.resource_url
                    )
                ):
                    issues[iid]["issue_metron_url"] = page
    return parents, issues
