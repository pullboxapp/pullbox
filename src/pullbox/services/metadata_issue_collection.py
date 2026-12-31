"""Collect story and alternate cover observations independently of field priority."""

from collections.abc import Iterable
from copy import copy

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.schemas.metadata_sources import ProviderIssueRead, SourceCapability, SourceStatus
from pullbox.services.character_registry import index_issue_cast
from pullbox.services.creator_registry import index_credits
from pullbox.services.gcd_unnumbered import needs_edition_check, verify_standalone_issue
from pullbox.services.metadata_cover_listings import save_cover_listings
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_issue_contents import save_issue_contents
from pullbox.services.metadata_series_refresh_state import RefreshEntityState, SeriesRefreshState
from pullbox.services.metron_crosslinks import reconcile_issue_references
from pullbox.services.variant_facts import record_gcd, record_primary


def matches_identity(
    parent: RefreshEntityState,
    member: RefreshEntityState,
    source: MetadataSource,
    profile: ProviderIssueRead,
) -> bool:
    """Require the same verified issue and parent, with no conflicting cross-IDs."""
    links = {ref.namespace: ref.external_id for ref in member.identities}
    parents = {ref.namespace: ref.external_id for ref in parent.identities}
    namespace = source.identity_namespace
    return not (
        profile.source != source
        or profile.identity_namespace != namespace
        or profile.external_id != links.get(namespace)
        or profile.series_external_id != parents.get(namespace)
        or any(
            ref.entity_kind != MetadataEntityKind.ISSUE
            or links.get(ref.namespace, ref.external_id) != ref.external_id
            for ref in profile.cross_identities
        )
    )


async def matches_issue(
    reader: MetadataSourceRegistry,
    before: SeriesRefreshState,
    source: MetadataSource,
    profile: ProviderIssueRead,
    *,
    cache_only: bool = True,
) -> bool:
    """Require the same verified issue, parent and designation as the editor."""
    member = before.issues[0]
    try:
        profile = await reconcile_issue_references(
            reader,
            profile,
            member.identities,
            before.series.identities,
            member.values.issue_number_text,
            member.values.upc,
        )
        if not matches_identity(before.series, member, source, profile):
            return False
        if needs_edition_check(profile, member.gcd_edition):
            await verify_standalone_issue(
                reader,
                profile,
                member.values.issue_number_text,
                before.series.values.year_start,
                store_date=member.values.store_date,
                witnesses=member.witnesses,
                approved=member.gcd_edition,
                cache_only=cache_only,
            )
            return True
        return (
            normalize_issue_number_text(profile.issue_number_text)
            == member.values.issue_number_text
        )
    except ValueError:
        return False


async def catalog_only(
    registry: MetadataSourceRegistry,
    before: SeriesRefreshState,
    sources: Iterable[MetadataSource],
) -> list[ProviderIssueRead]:
    """Use local data only for linked providers skipped by the field cascade."""
    links = {ref.namespace: ref.external_id for ref in before.issues[0].identities}
    profiles = []
    for source in sources:
        identifier = links.get(source.identity_namespace)
        if (
            not identifier
            or registry.source_availability(source, SourceCapability.ISSUE_DETAILS) is not None
        ):
            continue
        if source is MetadataSource.GCD_LOCAL:
            # Never enable full story reads on the caller's shared registry.
            reader = copy(registry)
            reader.include_issue_contents = True
            result = await reader.issue(source, identifier)
            if result.status is not SourceStatus.OK or result.data is None:
                continue
            profile = result.data
        elif registry.read_cache and source in {
            MetadataSource.METRON_API,
            MetadataSource.COMICVINE_API,
            MetadataSource.GCD_API_V2,
        }:
            revision = registry.runtime[source].policy.cache_revision
            hit = await registry.read_cache.peek_issue(source, revision, identifier)
            if not hit:
                continue
            profile = hit[1]
        else:
            continue
        if (
            profile.indexed_contents
            or profile.creator_credits
            or profile.alternate_covers
            or profile.resource_ids.get("characters")
        ) and await matches_issue(registry, before, source, profile):
            profiles.append(profile)
    return profiles


async def save_issue_catalog(
    session: AsyncSession,
    issue_id: int,
    profiles: Iterable[ProviderIssueRead],
    *,
    accept_publication: bool = True,
) -> None:
    """Save only after the caller rechecks the linked issue inside its write scope."""
    from pullbox.services.publication_classification import record_issue

    for profile in profiles:
        if accept_publication:
            await record_issue(session, issue_id, profile)
        await index_issue_cast(session, issue_id, profile)
        await index_credits(
            session,
            issue_id,
            profile.source.value,
            profile.external_id,
            profile.series_external_id,
            profile.creator_credits,
            cover_upc=profile.edition_choices.upc if profile.edition_choices else None,
        )
        if profile.alternate_covers:
            await save_cover_listings(
                session,
                issue_id,
                profile.source.value,
                profile.external_id,
                profile.alternate_covers,
            )
        if edition := profile.edition_choices:
            await record_primary(
                session,
                issue_id,
                profile.source.value,
                profile.external_id,
                edition.upc or edition.gtin,
                edition.isbn,
                None,
            )
        if profile.source == MetadataSource.GCD_LOCAL and profile.front_credits:
            await record_gcd(session, issue_id, profile.external_id, profile.front_credits)
        if profile.indexed_contents:
            await save_issue_contents(session, issue_id, profile)
