"""Page verified provider occurrences before expanding their own relationships."""

from collections import defaultdict

from sqlalchemy import Select, and_, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.content_classification import LocgKind
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import (
    CreatorCredit,
    CreatorProfile,
    Issue,
    IssueContent,
    IssueLabelName,
    LibraryCharacter,
    LibrarySubject,
    SubjectMembership,
)
from pullbox.models.content_attribution import ContentAppearance, ContentCredit, ContentLabel
from pullbox.models.content_references import ContentArcReference, ContentReprint
from pullbox.schemas.api_relationships import (
    ArcReference,
    ContentEntry,
    EntryAppearance,
    EntryCredit,
    ReprintReference,
)
from pullbox.services import (
    character_registry,
    creator_profiles,
    story_evidence,
    subject_relationships,
)
from pullbox.utilities.export_links import provider_rows


async def occurrences(
    db: AsyncSession, issue: Issue, kind: LocgKind | None
) -> Select[IssueContent]:
    # Ask for the parent ID explicitly: a standalone edition need not have a series claim.
    parents, children = await provider_rows(db, {issue.series_id}, {issue.id}, {"series_locg_id"})
    matches = []
    for ns, sources in (
        ("locg", ("locg",)),
        ("gcd", (MetadataSource.GCD_LOCAL.value, MetadataSource.GCD_API_V2.value)),
    ):
        parent = parents.get(issue.series_id, {}).get(f"series_{ns}_id")
        child = children.get(issue.id, {}).get(f"issue_{ns}_id")
        if parent and child:
            matches.append(
                and_(
                    IssueContent.source.in_(sources),
                    IssueContent.series_external_id == parent,
                    IssueContent.issue_external_id == child,
                )
            )
    query = select(IssueContent).where(IssueContent.issue_id == issue.id, or_(false(), *matches))
    if kind:
        query = query.where(func.coalesce(IssueContent.content_kind, "unclassified") == kind)
    return query.order_by(IssueContent.sequence_number, IssueContent.source, IssueContent.id)


async def _credits(db: AsyncSession, iid: int, entries: dict[int, ContentEntry]) -> None:
    by_source = {(entry.source, entry.external_id): entry for entry in entries.values()}
    # Only join by the occurrence and the provider's person ID. Literal credits
    # without an ID remain displayable, but cannot name a profile.
    profiles: dict[tuple[int, str], int] = {}
    observations: list[tuple[ContentEntry, CreatorCredit, str, str]] = []
    query = (
        creator_profiles.verified_credits()
        .where(
            Issue.id == iid,
            CreatorCredit.content_external_id.in_([e.external_id for e in entries.values()]),
        )
        .with_only_columns(CreatorCredit, CreatorProfile.external_id, CreatorProfile.name)
        .order_by(CreatorCredit.position, CreatorCredit.id)
    )
    for credit, external, name in await db.execute(query):
        if not credit.content_external_id:
            continue
        if entry := by_source.get((credit.source, credit.content_external_id)):
            profiles[entry.id, external] = credit.profile_id
            observations.append((entry, credit, external, name))

    raw: dict[tuple[int, str], set[str]] = defaultdict(set)
    for row in await db.scalars(
        select(ContentCredit)
        .where(ContentCredit.content_id.in_(entries.keys()))
        .order_by(ContentCredit.position, ContentCredit.id)
    ):
        entry = entries[row.content_id]
        external_id = row.linked_person_id if entry.source == "locg" else row.creator_external_id
        if external_id:
            raw[entry.id, external_id].add(row.external_id or "")
        entry.credits.append(
            EntryCredit(
                profile_id=profiles.get((entry.id, external_id)) if external_id else None,
                external_id=external_id,
                name=row.creator_name or row.literal_text,
                credited_as=row.credited_as or row.credit_name,
                role=row.role,
                uncertain=row.uncertain,
            )
        )
    # Some provider indexes supply structured credits without ContentCredit rows.
    for entry, credit, external, name in observations:
        existing = raw.get((entry.id, external))
        if existing and (not credit.credit_id or credit.credit_id in existing):
            continue
        entry.credits.append(
            EntryCredit(
                profile_id=credit.profile_id,
                external_id=external,
                name=name,
                credited_as=credit.credited_as,
                role=credit.raw_role or credit.role,
                uncertain=None,
            )
        )


async def _appearances(db: AsyncSession, iid: int, entries: dict[int, ContentEntry]) -> None:
    a = ContentAppearance
    rows = list(
        await db.scalars(
            select(a).where(a.content_id.in_(entries.keys())).order_by(a.kind, a.position, a.id)
        )
    )
    if not rows:
        return
    profiles: dict[int, int] = {}
    if any(row.kind == "characters" for row in rows):
        query = (
            character_registry.appearances(include_supplemental=True)
            .where(Issue.id == iid, a.content_id.in_(entries.keys()))
            .with_only_columns(a.id, LibraryCharacter.id)
        )
        for aid, pid in await db.execute(query):
            profiles[aid] = pid
    if any(row.kind != "characters" for row in rows):
        saved = (await subject_relationships.read(db, [iid]))[iid]
        navigable = {s.profile_id for s in saved if s.profile_id is not None}
        if navigable:
            subjects = (
                select(a.id, LibrarySubject.id)
                .join(SubjectMembership, SubjectMembership.content_appearance_id == a.id)
                .join(LibrarySubject, LibrarySubject.id == SubjectMembership.subject_id)
                .join(IssueContent, IssueContent.id == a.content_id)
                .where(
                    a.content_id.in_(entries.keys()),
                    LibrarySubject.id.in_(navigable),
                    LibrarySubject.source == IssueContent.source,
                    LibrarySubject.kind == a.kind,
                    LibrarySubject.external_id == a.resource_external_id,
                    LibrarySubject.universe_id == func.coalesce(a.universe_external_id, ""),
                )
            )
            for aid, pid in await db.execute(subjects):
                profiles[aid] = pid
    for row in rows:
        member = EntryAppearance.model_validate(row)
        member.profile_id = profiles.get(row.id)
        entries[row.content_id].appearances.append(member)


async def expand(db: AsyncSession, iid: int, rows: list[IssueContent]) -> list[ContentEntry]:
    if not rows:
        return []
    proof = (
        (await story_evidence.inferred_stories(db, [iid])).get(iid)
        if any(r.content_kind == "unclassified" for r in rows)
        else None
    )
    entries = {
        row.id: ContentEntry.model_validate(
            dict(
                id=row.id,
                source=row.source,
                external_id=row.external_id,
                sequence=row.sequence_number,
                type=row.content_type,
                kind=row.content_kind or "unclassified",
                inferred_story=proof is not None and proof.content_id == row.id,
                title=row.title,
                title_inferred=row.title_inferred,
                feature=row.feature,
                synopsis=row.synopsis,
                page_count_thousandths=row.page_count_thousandths,
                page_count_uncertain=row.page_count_uncertain,
            )
        )
        for row in rows
    }
    await _credits(db, iid, entries)
    await _appearances(db, iid, entries)
    for cid, kind, name in await db.execute(
        select(ContentLabel.content_id, ContentLabel.kind, IssueLabelName.name)
        .join(IssueLabelName, IssueLabelName.id == ContentLabel.label_id)
        .where(ContentLabel.content_id.in_(entries.keys()))
        .order_by(ContentLabel.position, ContentLabel.id)
    ):
        if kind == "genres":
            entries[cid].genres.append(name)
        elif kind == "keywords":
            entries[cid].keywords.append(name)
    for arc in await db.scalars(
        select(ContentArcReference)
        .where(ContentArcReference.content_id.in_(entries.keys()))
        .order_by(ContentArcReference.id)
    ):
        entries[arc.content_id].story_arcs.append(
            ArcReference(name=arc.name, external_id=arc.arc_external_id)
        )
    for ref in await db.scalars(
        select(ContentReprint)
        .where(ContentReprint.content_id.in_(entries.keys()))
        .order_by(ContentReprint.id)
    ):
        entries[ref.content_id].reprints.append(
            ReprintReference(
                direction=ref.direction,
                issue_external_id=ref.related_issue_external_id,
                story_external_id=ref.related_story_external_id,
            )
        )
    return list(entries.values())
