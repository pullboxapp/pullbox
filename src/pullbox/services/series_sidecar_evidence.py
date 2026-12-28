"""Local corroboration of provider-owned artwork in a previous series.json."""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.series_sidecar import SidecarProviderEvidence
from pullbox.models import Issue
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.schemas.metadata_sources import (
    MetadataFetch,
    ProviderIssueRead,
    ProviderSeriesRead,
    SourceCapability,
)
from pullbox.services.catalog_count_sync import complete_count
from pullbox.services.metadata_read_cache import retained_detail
from pullbox.services.metadata_series_artwork import representative_series_cover
from pullbox.services.metadata_series_refresh_state import SeriesRefreshState
from pullbox.services.provider_artwork import allowed_artwork_url


async def cover_evidence(
    session: AsyncSession, state: SeriesRefreshState
) -> tuple[SidecarProviderEvidence, ...]:
    parent = state.series
    if not parent.values.image_url or "image_url" in parent.overrides:
        return ()
    ids = {ref.namespace: ref.external_id for ref in parent.identities}
    evidence = []
    for policy in state.policies:
        source = policy.source
        external = ids.get(source.identity_namespace)
        if not external or not policy.enabled:
            continue
        profile = await retained_detail(
            session,
            source,
            policy.cache_revision,
            external,
            SourceCapability.SERIES_DETAILS,
            MetadataFetch[ProviderSeriesRead],
        )
        if not profile:
            continue
        members = (
            Issue.series_id == parent.local_id,
            IssueExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
            IssueExternalIdentity.identity_namespace == source.identity_namespace,
        )
        cover = profile.image_url
        if not cover and source is MetadataSource.METRON_API:
            # Metron series artwork can come from the first issue rather than
            # the series profile. Do not accept an arbitrary sibling's cover.
            first = await session.scalar(
                select(IssueExternalIdentity.external_id)
                .join(Issue)
                .where(*members)
                .order_by(Issue.issue_number, Issue.id)
                .limit(1)
            )
            if first:
                issue = await retained_detail(
                    session,
                    source,
                    policy.cache_revision,
                    first,
                    SourceCapability.ISSUE_DETAILS,
                    MetadataFetch[ProviderIssueRead],
                )
                if issue:
                    cover = representative_series_cover(source, external, [issue])
        if not cover or not allowed_artwork_url(cover):
            continue
        count = None
        if (
            cover != parent.values.image_url
            and 0 < (profile.issue_count or 0) < (parent.values.issue_count or 0)
            and await complete_count(session, parent)
        ):
            confirmed = await session.scalar(
                select(func.count(Issue.id.distinct())).join(IssueExternalIdentity).where(*members)
            )
            if confirmed == profile.issue_count:
                count = confirmed
        evidence.append(SidecarProviderEvidence(source, cover, count))
    return tuple(evidence)
