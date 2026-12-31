"""Creator details and unambiguous external identities, independent of selected credits."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

from sqlalchemy import String, cast, func, select
from sqlalchemy.orm import aliased

from pullbox.core.featured_names import resource_id
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import (
    Creator,
    CreatorCredit,
    CreatorProfile,
    Issue,
    IssueContent,
    IssueCoverListing,
    IssueCreator,
    IssueVariant,
    IssueVariantCredit,
    IssueVariantSource,
    Series,
)
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.providers.metadata.metron import MetronSource
from pullbox.schemas.metadata_sources import (
    MetadataDomain,
    MetadataFetch,
    SourceCapability,
    SourceStatus,
)
from pullbox.services import registry_owner
from pullbox.services.character_lifecycle import retire_creator_portraits
from pullbox.services.creator_registry import LEGACY_CV
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_source_reads import _read
from pullbox.services.metadata_sources import load_source_runtime

if TYPE_CHECKING:
    from sqlalchemy import Select
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.schemas.creator import CreatorDetails
    from pullbox.schemas.metadata_sources import SourcePolicyRead
    from pullbox.services.metadata_discovery import MetadataSourceAdapter

_READERS = {"metron": MetadataSource.METRON_API, "gcd": MetadataSource.GCD_LOCAL}
_CLAIMS = {"comicvine": CreatorProfile.metron_cv_id, "gcd": CreatorProfile.metron_gcd_id}
_locks: WeakValueDictionary[tuple[object, int], asyncio.Lock] = WeakValueDictionary()


def _credits() -> Select[CreatorCredit]:
    # Legacy billing is a fallback, not a second provider. Stop using it when
    # the user removes the credit or actual provider billing becomes available.
    observation = aliased(CreatorCredit)
    current = (
        select(IssueCreator.creator_id)
        .join(Creator, Creator.id == IssueCreator.creator_id)
        .where(
            IssueCreator.issue_id == Issue.id,
            IssueCreator.creator_id == CreatorProfile.creator_id,
            IssueCreator.role == CreatorCredit.raw_role,
            cast(Creator.comicvine_id, String) == CreatorProfile.external_id,
        )
        .correlate(Issue, CreatorProfile, CreatorCredit)
    )
    observed = select(observation.id).where(
        observation.identity_id == CreatorCredit.identity_id, observation.source != LEGACY_CV
    )
    # Billing can be returned without a full story record. An existing record
    # that explicitly belongs to another issue or parent is contradictory.
    conflicting = select(IssueContent.id).where(
        IssueContent.issue_id == Issue.id,
        IssueContent.source == CreatorCredit.source,
        IssueContent.external_id == CreatorCredit.content_external_id,
        (IssueContent.issue_external_id != IssueExternalIdentity.external_id)
        | (
            IssueContent.series_external_id
            != func.coalesce(
                SeriesExternalIdentity.external_id, CreatorCredit.edition_parent_external_id
            )
        ),
    )
    return (
        select(CreatorCredit)
        .join(IssueExternalIdentity, IssueExternalIdentity.id == CreatorCredit.identity_id)
        .join(Issue, Issue.id == IssueExternalIdentity.issue_id)
        .join(Series, Series.id == Issue.series_id)
        .outerjoin(SeriesExternalIdentity, SeriesExternalIdentity.id == CreatorCredit.parent_id)
        .where(
            CreatorCredit.profile_id == CreatorProfile.id,
            ~conflicting.exists(),
            (CreatorCredit.source != LEGACY_CV)
            | (
                current.exists()
                & ~observed.exists()
                & (cast(Issue.comicvine_id, String) == IssueExternalIdentity.external_id)
                & (cast(Series.comicvine_id, String) == SeriesExternalIdentity.external_id)
            ),
            IssueExternalIdentity.identity_namespace == CreatorProfile.namespace,
            registry_owner.verified(CreatorCredit),
            CreatorCredit.parent_id.is_not(None) | (CreatorCredit.source == "locg"),
        )
    )


def verified_credits() -> Select[CreatorCredit]:
    return _credits().join(CreatorProfile, CreatorProfile.id == CreatorCredit.profile_id)


def verified_variant_credits() -> Select[IssueVariantCredit]:
    """Only a linked alternate listing can attest cover work. Never use file ownership."""
    link, parent = IssueExternalIdentity, SeriesExternalIdentity
    credit, listing = IssueVariantCredit, IssueCoverListing
    return (
        select(credit)
        .join(IssueVariantSource, IssueVariantSource.id == credit.source_id)
        .join(IssueVariant, IssueVariant.id == IssueVariantSource.variant_id)
        .join(listing, listing.id == IssueVariantSource.listing_id)
        .join(link, link.id == listing.identity_id)
        .join(Issue, Issue.id == link.issue_id)
        .join(
            parent,
            (parent.series_id == Issue.series_id)
            & (parent.identity_namespace == link.identity_namespace),
        )
        .join(CreatorProfile, CreatorProfile.id == credit.profile_id)
        .where(
            IssueVariant.issue_id == Issue.id,
            IssueVariant.variant_key != "primary",
            link.verification_state == "verified",
            parent.verification_state == "verified",
            CreatorProfile.namespace == link.identity_namespace,
            listing.source == credit.source,
            ((link.identity_namespace == "gcd") & credit.source.in_(("gcd_local", "gcd_api_v2")))
            | ((link.identity_namespace == "locg") & (credit.source == "locg"))
            | ((link.identity_namespace == "metron") & (credit.source == "metron_api")),
        )
    )


def verified(series_id: int | None = None) -> Select[CreatorProfile]:
    credit = _credits().correlate(CreatorProfile)
    if series_id is not None:
        credit = credit.where(Issue.series_id == series_id)
    return select(CreatorProfile).where(credit.exists()).execution_options(populate_existing=True)


async def _owner(db: AsyncSession, namespace: str, key: str) -> CreatorProfile | None:
    # Check for competing claims across the library, not just within this issue.
    matches = await db.scalars(
        verified()
        .where(
            CreatorProfile.namespace == "metron",
            CreatorProfile.checked_at.is_not(None),
            _CLAIMS[namespace] == key,
        )
        .limit(2)
    )
    people = matches.all()
    return people[0] if len(people) == 1 else None


async def explicit_group(db: AsyncSession, profile_id: int) -> tuple[CreatorProfile, ...]:
    """Resolve live claims in either direction. An absent or disputed ID is not a link."""
    person = await db.scalar(verified().where(CreatorProfile.id == profile_id))
    if person is None:
        return ()
    if person.namespace in _CLAIMS:
        anchor = await _owner(db, person.namespace, person.external_id)
        if anchor is None:
            return (person,)
    elif person.namespace == "metron" and person.checked_at:
        anchor = person
    else:
        return (person,)
    people = [anchor]
    for namespace, column in _CLAIMS.items():
        key = resource_id(getattr(anchor, column.key))
        if not key or await _owner(db, namespace, key) is not anchor:
            continue
        target = await db.scalar(
            verified().where(
                CreatorProfile.namespace == namespace,
                CreatorProfile.external_id == key,
            )
        )
        if target:
            people.append(target)
    return tuple(people) if person in people else (person,)


async def group(db: AsyncSession, profile_id: int) -> tuple[CreatorProfile, ...]:
    from pullbox.services.creator_links import resolve_group

    return await resolve_group(db, profile_id)


async def _registry(db: AsyncSession, source: MetadataSource) -> MetadataSourceRegistry:
    return MetadataSourceRegistry(
        await load_source_runtime(db, gcd_api_enabled=False, sources=frozenset({source}))
    )


async def _read_profile(
    db: AsyncSession,
    namespace: str,
    key: str,
    revision: int | None = None,
    checksum: str | None = None,
) -> MetadataFetch[CreatorDetails]:
    source = _READERS[namespace]
    cap = SourceCapability.ISSUE_DETAILS
    reader = await _registry(db, source)
    if reader.source_availability(source, cap) is not None:
        return MetadataFetch(status=SourceStatus.DISABLED)
    runtime = reader.runtime[source]
    if revision is not None and (
        runtime.policy.revision != revision
        or (
            namespace == "gcd"
            and (not runtime.gcd_snapshot or runtime.gcd_snapshot.sha256 != checksum)
        )
    ):
        return MetadataFetch(status=SourceStatus.DISABLED)
    await db.rollback()

    async def read(
        adapter: MetadataSourceAdapter, _validator: str | None
    ) -> MetadataFetch[CreatorDetails]:
        if not isinstance(adapter, (MetronSource, GcdLocalSource)):
            raise ValueError("Unsupported creator source")
        return await adapter.creator(key)

    def validate(data: CreatorDetails) -> None:
        if data.external_id != key:
            raise ValueError("Different creator identity")

    result = await _read(reader, source, cap, read, validate, None)
    current = await _registry(db, source)
    if (
        current.source_availability(source, cap) is not None
        or current.runtime[source].policy.revision != runtime.policy.revision
        or current.runtime[source].gcd_snapshot != runtime.gcd_snapshot
    ):
        return MetadataFetch(status=SourceStatus.DISABLED)
    return result


async def _fetch(db: AsyncSession, namespace: str, key: str) -> CreatorDetails | None:
    return (await _read_profile(db, namespace, key)).data


async def _store(db: AsyncSession, person: CreatorProfile, data: CreatorDetails) -> None:
    if person.image_url and data.image_url and person.image_url != data.image_url:
        await retire_creator_portraits(db, [(person.namespace, person.external_id)])
    person.name = data.name
    person.aliases = data.aliases
    person.biography = data.biography
    person.resource_url = data.resource_url or person.resource_url
    person.image_url = data.image_url or person.image_url
    if person.namespace == "metron":
        person.metron_cv_id = data.cv_id
        person.metron_gcd_id = data.gcd_id
    person.checked_at = datetime.now(UTC)
    await db.flush()
    db.expunge(person)
    await db.commit()


async def enrich_profile(
    db: AsyncSession,
    profile_id: int,
    key: str,
    series_id: int | None,
    source: str,
    revision: int,
    checksum: str | None,
    *,
    expected_checked_at: str | None = None,
) -> SourceStatus:
    """Serialize with on-demand reads and recheck scope on both sides of provider I/O."""
    namespace = MetadataSource(source).identity_namespace.value
    if _READERS.get(namespace) != source or not resource_id(key):
        return SourceStatus.NOT_QUERIED
    async with _locks.setdefault((db.bind, profile_id), asyncio.Lock()):
        query = verified(series_id).where(
            CreatorProfile.id == profile_id,
            CreatorProfile.namespace == namespace,
            CreatorProfile.external_id == key,
        )
        person = await db.scalar(query)
        if not person:
            return SourceStatus.NOT_QUERIED
        if (person.checked_at.isoformat() if person.checked_at else None) != expected_checked_at:
            return SourceStatus.NOT_MODIFIED
        response = await _read_profile(db, namespace, key, revision, checksum)
        if response.status != SourceStatus.OK:
            return response.status
        if not response.data or response.data.external_id != key or not response.data.name.strip():
            return SourceStatus.INCOMPATIBLE_RESPONSE
        person = await db.scalar(query.with_for_update())
        if not person:
            return SourceStatus.NOT_QUERIED
        if (person.checked_at.isoformat() if person.checked_at else None) != expected_checked_at:
            return SourceStatus.NOT_MODIFIED
        await _store(db, person, response.data)
        return SourceStatus.OK


async def details(db: AsyncSession, profile_id: int) -> CreatorProfile | None:
    """Read at most one profile on a cache miss; do no provider I/O in a transaction."""
    async with _locks.setdefault((db.bind, profile_id), asyncio.Lock()):
        query = verified().where(CreatorProfile.id == profile_id)
        person = await db.scalar(query)
        if not person or person.checked_at or person.namespace not in _READERS:
            return person
        namespace, key = person.namespace, person.external_id
        if not resource_id(key):
            return None
        data = await _fetch(db, namespace, key)
        person = await db.scalar(query.with_for_update())
        if not person or (person.namespace, person.external_id) != (namespace, key):
            return None
        if not data or data.external_id != key or person.checked_at:
            return person
        await _store(db, person, data)
        return person


def provider_ranks(policies: list[SourcePolicyRead], domain: MetadataDomain) -> dict[str, int]:
    """Use the same namespace priorities for issue cards and the creator modal."""
    ranks: dict[str, int] = {}
    for policy in policies:
        if policy.enabled:
            namespace = policy.source.identity_namespace.value
            rank = policy.domain_priorities.get(domain, policy.priority)
            ranks[namespace] = min(rank, ranks.get(namespace, 1002))
        if policy.locg_priority:
            ranks["locg"] = policy.locg_priority.rank(domain)
    return ranks


def presentation(
    people: tuple[CreatorProfile, ...], policies: list[SourcePolicyRead]
) -> dict[str, object]:
    """Apply configured priority to each field, without mutating the source profiles."""
    ranks = provider_ranks(policies, MetadataDomain.CORE)
    ordered = sorted(people, key=lambda p: (ranks.get(p.namespace, 1002), p.namespace))
    primary = ordered[0]
    bio = next((p for p in ordered if p.biography), None)
    aliases = []
    seen = {primary.name.casefold()}
    for person in ordered:
        for alias in person.aliases or ():
            if alias.strip() and alias.strip().casefold() not in seen:
                aliases.append(alias.strip())
                seen.add(alias.strip().casefold())
    return dict(
        name=primary.name,
        name_source=primary.namespace,
        aliases=aliases,
        biography=bio.biography if bio else None,
        biography_source=bio.namespace if bio else None,
    )
