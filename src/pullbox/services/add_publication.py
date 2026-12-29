"""Edition and naming evidence shared by series creation and Story Arc seeding."""

from collections.abc import Iterable
from itertools import batched

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.naming_fields import NamingMetadata
from pullbox.core.publication import legacy_publication, normalize
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.metadata_sources import ProviderSeriesRead
from pullbox.schemas.publication import PublicationFacts
from pullbox.services.publication_classification import PublicationTarget, classifications


def folder_facts(facts: PublicationFacts, series_type: str | None) -> PublicationFacts:
    """Preview the same fallback labels as a newly saved series, not issue-specific facts."""
    return legacy_publication(series_type).model_copy(
        update=facts.model_dump(exclude_defaults=True)
    )


def add_naming(
    profile: ProviderSeriesRead, *, imprint: str | None = None, series_type: str | None = None
) -> NamingMetadata:
    ids = {profile.identity_namespace.value: profile.external_id}
    if profile.source is MetadataSource.METRON_API:
        for ref in profile.cross_identities:
            if ref.entity_kind is MetadataEntityKind.SERIES and ref.namespace in (
                IdentityNamespace.COMICVINE,
                IdentityNamespace.GCD,
            ):
                ids[ref.namespace.value] = ref.external_id
    binding = profile.publication_choices.get("binding")
    dimensions = profile.publication_choices.get("dimensions")
    facts = normalize(
        title=profile.title,
        label=profile.series_type,
        publication=profile.publication_type,
        publishing=profile.publishing_format,
        binding=binding if isinstance(binding, str) else None,
        dimensions=dimensions if isinstance(dimensions, str) else None,
    )
    return NamingMetadata(
        series_ids=ids, facts=folder_facts(facts, series_type), fields={"Imprint": imprint or ""}
    )


async def matching_book(
    session: AsyncSession,
    title: str,
    year: int | None,
    binding: str | None,
    *,
    conservative: bool = False,
) -> bool:
    """A name is not identity. Flag likely duplicates, never adopt by title."""
    if not conservative and (not year or not binding):
        return False
    same_title = (func.lower(Series.title) == func.lower(title), Series.year_start == year)
    if not binding:
        return await session.scalar(select(Series.id).where(*same_title).limit(1)) is not None
    rows = (
        await session.execute(
            select(
                Series.id,
                Series.issue_count,
                Series.series_type,
                Series.binding,
                Issue.id.label("issue_id"),
                Issue.issue_type,
            )
            .outerjoin(Issue, and_(Issue.series_id == Series.id, Series.issue_count == 1))
            .where(*same_title)
        )
    ).all()
    if not rows:
        return False
    if conservative and any(row.issue_count != 1 for row in rows):
        return True
    targets = [
        PublicationTarget(row.id, row.series_type, row.binding, row.issue_id, row.issue_type)
        for row in rows
        if row.issue_count == 1
    ]
    for current in await classifications(
        session, targets, editor=True, include_registered_file=False
    ):
        if not current.binding or "binding" in current.conflicts:
            if conservative:
                return True
        elif current.binding == binding:
            return True
    return False


async def verified_gcd_books(
    session: AsyncSession, pairs: Iterable[tuple[str, str]]
) -> dict[str, Issue]:
    """Only verified GCD IDs for the same sole library #1 can bridge [nn]."""
    parents = SeriesExternalIdentity
    members = IssueExternalIdentity
    expected = {issue_id: parent_id for parent_id, issue_id in pairs}
    result = {}
    for batch in batched(expected, 200):
        rows = await session.execute(
            select(Issue, parents.external_id, members.external_id)
            .join(Series, Series.id == Issue.series_id)
            .join(parents, parents.series_id == Series.id)
            .join(members, members.issue_id == Issue.id)
            .where(
                parents.identity_namespace == IdentityNamespace.GCD,
                members.identity_namespace == IdentityNamespace.GCD,
                parents.verification_state == IdentityVerificationState.VERIFIED,
                members.verification_state == IdentityVerificationState.VERIFIED,
                members.external_id.in_(batch),
                Series.issue_count == 1,
                select(func.count(Issue.id))
                .where(Issue.series_id == Series.id)
                .correlate(Series)
                .scalar_subquery()
                == 1,
            )
            .with_for_update()
        )
        for issue, parent_id, issue_id in rows:
            if expected[issue_id] == parent_id and issue.effective_issue_number_text == "1":
                result[issue_id] = issue
    return result
