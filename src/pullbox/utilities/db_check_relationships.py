"""Read-only, library-wide checks for metadata ownership, not descriptive differences."""

from collections.abc import AsyncIterator, Iterator
from itertools import batched
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Select,
    String,
    case,
    cast,
    func,
    literal,
    or_,
    select,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.base import Base
from pullbox.models.character import CharacterOccurrence, LibraryCharacter
from pullbox.models.content_attribution import ContentAppearance
from pullbox.models.creator import CreatorCredit, CreatorProfile
from pullbox.models.issue import IssueContent
from pullbox.models.issue_edition import IssueCoverListing
from pullbox.models.issue_variant import (
    IssueVariant,
    IssueVariantCredit,
    IssueVariantIdentifier,
    IssueVariantSource,
    LibraryFileVariant,
)
from pullbox.models.locg_edition_parent import LocgEditionParent
from pullbox.models.metadata_identity import (
    IssueExternalIdentity as Link,
)
from pullbox.models.metadata_identity import (
    IssueIdentityEvent,
    IssueProviderObservation,
    SeriesProviderObservation,
)
from pullbox.models.metadata_identity import (
    SeriesExternalIdentity as Parent,
)
from pullbox.models.publication import PublicationClassification
from pullbox.models.publisher import Imprint
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcExternalIdentity,
    StoryArcPlacement,
)
from pullbox.services import registry_owner
from pullbox.services.file_variants import placement
from pullbox.utilities.schemas import DBCheckPreviewFinding

Check = tuple[str, str, str, Select[Any]]


def _namespace(column: Any) -> Any:
    names = {s.value: s.identity_namespace.value for s in MetadataSource}
    names["comicvine_legacy"] = "comicvine"
    return case(names, value=column, else_=column)


def _providers() -> Iterator[Check]:
    edition = LocgEditionParent
    event = IssueIdentityEvent
    yield (
        "provider_parent",
        "issue",
        "Verified issue link without a matching series or edition parent. Review Metadata Sources.",
        select(Link.issue_id)
        .join(Issue, Issue.id == Link.issue_id)
        .outerjoin(
            Parent,
            (Parent.series_id == Issue.series_id)
            & (Parent.identity_namespace == Link.identity_namespace)
            & (Parent.verification_state == "verified"),
        )
        .outerjoin(
            edition, (Link.identity_namespace == "locg") & (edition.issue_identity_id == Link.id)
        )
        .where(Link.verification_state == "verified", Parent.id.is_(None), edition.id.is_(None)),
    )
    yield (
        "edition",
        "issue",
        "Review the LOCG edition confirmation and parent series.",
        (
            select(Link.issue_id)
            .select_from(edition)
            .join(Link, Link.id == edition.issue_identity_id)
            .join(event, event.id == edition.confirmation_id)
            .where(
                or_(
                    Link.identity_namespace != "locg",
                    Link.verification_state != "verified",
                    Link.revision != edition.identity_revision,
                    Link.external_id != edition.external_id,
                    event.issue_id != Link.issue_id,
                    event.external_id != Link.external_id,
                    event.identity_namespace != "locg",
                    event.verification_state != "verified",
                )
            )
        ),
    )
    for model, link, owner, field, kind in (
        (Issue, Link, Link.issue_id, PublicationClassification.issue_identity_id, "issue"),
        (Series, Parent, Parent.series_id, PublicationClassification.series_identity_id, "series"),
    ):
        pub = PublicationClassification
        yield (
            "classification",
            kind,
            "Publication details no longer match the provider link. Review Metadata Sources.",
            (
                select(owner)
                .select_from(pub)
                .join(link, link.id == field)
                .where(
                    or_(
                        pub.external_id != link.external_id,
                        pub.identity_revision != link.revision,
                        _namespace(pub.source) != link.identity_namespace,
                    )
                )
            ),
        )
        yield (
            "comicvine",
            kind,
            "The saved Comic Vine ID disagrees with the verified link. Review Metadata Sources.",
            (
                select(owner)
                .join(model, model.id == owner)
                .where(
                    link.identity_namespace == "comicvine",
                    link.verification_state == "verified",
                    model.comicvine_id > 0,
                    cast(model.comicvine_id, String) != link.external_id,
                )
            ),
        )
    observation = IssueProviderObservation
    yield (
        "issue_observation",
        "issue",
        "The saved provider comparison no longer matches the issue or series link.",
        (
            select(Link.issue_id)
            .select_from(observation)
            .join(Link, Link.id == observation.identity_id)
            .join(Issue, Issue.id == Link.issue_id)
            .join(Parent, Parent.id == observation.parent_id)
            .where(
                or_(
                    Parent.series_id != Issue.series_id,
                    Parent.identity_namespace != Link.identity_namespace,
                    _namespace(observation.source) != Link.identity_namespace,
                    Parent.revision != observation.parent_revision,
                    Link.revision != observation.identity_revision,
                )
            )
        ),
    )
    yield (
        "series_observation",
        "series",
        "The saved provider comparison no longer matches the series link.",
        (
            select(Parent.series_id)
            .join(SeriesProviderObservation, SeriesProviderObservation.identity_id == Parent.id)
            .where(Parent.external_id != SeriesProviderObservation.external_id)
        ),
    )
    yield (
        "series_imprint",
        "series",
        "Review the imprint and its publisher.",
        (
            select(Series.id)
            .join(Imprint, Imprint.id == Series.imprint_id)
            .where(Imprint.publisher_id.is_distinct_from(Series.publisher_id))
        ),
    )
    yield (
        "issue_imprint",
        "issue",
        "The issue imprint belongs to a different publisher. Review the series.",
        (
            select(Issue.id)
            .join(Series, Series.id == Issue.series_id)
            .join(Imprint, Imprint.id == Issue.imprint_id)
            .where(Imprint.publisher_id.is_distinct_from(Series.publisher_id))
        ),
    )


def _contents() -> Iterator[Check]:
    story = IssueContent
    edition = LocgEditionParent
    yield (
        "content",
        "issue",
        "Review the provider issue and series for the saved story records.",
        (
            select(story.issue_id)
            .join(Issue, Issue.id == story.issue_id)
            .outerjoin(
                Link,
                (Link.issue_id == Issue.id) & (Link.identity_namespace == _namespace(story.source)),
            )
            .outerjoin(
                Parent,
                (Parent.series_id == Issue.series_id)
                & (Parent.identity_namespace == Link.identity_namespace),
            )
            .outerjoin(edition, edition.issue_identity_id == Link.id)
            .where(
                or_(
                    Link.external_id.is_distinct_from(story.issue_external_id),
                    func.coalesce(Parent.external_id, edition.parent_external_id).is_distinct_from(
                        story.series_external_id
                    ),
                )
            )
        ),
    )
    # Provider billing may legitimately exist without the corresponding full story.
    for row, reason, description in (
        (CreatorCredit, "credit", "Review creator credits against the verified provider links."),
        (
            CharacterOccurrence,
            "character",
            "Review character appearances against the verified provider links.",
        ),
    ):
        query = (
            select(Link.issue_id)
            .select_from(row)
            .join(Link, Link.id == row.identity_id)
            .join(Issue, Issue.id == Link.issue_id)
            .outerjoin(Parent, Parent.id == row.parent_id)
            .outerjoin(edition, edition.issue_identity_id == Link.id)
        )
        invalid: list[ColumnElement[bool]] = [
            registry_owner.verified(row).is_not(True),
            (row.parent_id.is_(None))
            & (edition.parent_external_id.is_distinct_from(row.edition_parent_external_id)),
        ]
        if row is CreatorCredit:
            query = query.join(CreatorProfile, CreatorProfile.id == row.profile_id)
            invalid.extend(
                [
                    CreatorProfile.namespace != Link.identity_namespace,
                    _namespace(row.source) != Link.identity_namespace,
                ]
            )
        else:
            query = (
                query.join(
                    LibraryCharacter, LibraryCharacter.id == CharacterOccurrence.character_id
                )
                .outerjoin(
                    ContentAppearance, ContentAppearance.id == CharacterOccurrence.appearance_id
                )
                .outerjoin(story, story.id == ContentAppearance.content_id)
            )
            invalid.extend(
                [
                    _namespace(LibraryCharacter.source) != Link.identity_namespace,
                    story.issue_id != Link.issue_id,
                    story.source != LibraryCharacter.source,
                ]
            )
        yield reason, "issue", description, query.where(or_(*invalid))


def _variants() -> Iterator[Check]:
    cover = IssueCoverListing
    variant = IssueVariant
    source = IssueVariantSource
    query = (
        select(variant.issue_id)
        .select_from(source)
        .join(variant, variant.id == source.variant_id)
        .outerjoin(cover, cover.id == source.listing_id)
        .join(Link, Link.id == func.coalesce(source.identity_id, cover.identity_id))
    )
    yield (
        "variant_owner",
        "issue",
        "Review the cover variant. Its provider source belongs to another issue or provider.",
        query.where(
            or_(
                Link.issue_id != variant.issue_id,
                _namespace(cover.source) != Link.identity_namespace,
            )
        ),
    )
    yield (
        "variant_credit",
        "issue",
        "Review the cover artist and provider for this variant.",
        (
            query.join(IssueVariantCredit, IssueVariantCredit.source_id == source.id)
            .join(CreatorProfile, CreatorProfile.id == IssueVariantCredit.profile_id)
            .where(
                or_(
                    _namespace(IssueVariantCredit.source) != Link.identity_namespace,
                    CreatorProfile.namespace != Link.identity_namespace,
                )
            )
        ),
    )
    yield (
        "variant_code",
        "issue",
        "Review the provider for this variant identifier.",
        (
            query.join(IssueVariantIdentifier, IssueVariantIdentifier.source_id == source.id).where(
                _namespace(IssueVariantIdentifier.source) != Link.identity_namespace
            )
        ),
    )


def _chapters() -> Iterator[Check]:
    chapter = IssueStoryArc
    arc = StoryArcExternalIdentity
    active = (
        select(chapter.story_arc_id)
        .join(StoryArc, StoryArc.id == chapter.story_arc_id)
        .where(StoryArc.lifecycle == "active", chapter.resolution_state == "resolved")
    )
    yield (
        "detached",
        "story_arc",
        "A resolved chapter has no issue. Review missing matches.",
        active.where(chapter.issue_id.is_(None)),
    )
    # Manual confirmations can intentionally point to a different edition.
    provider = chapter.evidence["provider"].as_string()
    yield (
        "chapter",
        "story_arc",
        "An exact chapter match no longer agrees with the provider IDs. Review matches.",
        (
            active.join(Issue, Issue.id == chapter.issue_id)
            .outerjoin(
                Link,
                (Link.issue_id == Issue.id)
                & (Link.identity_namespace == provider)
                & (Link.verification_state == "verified"),
            )
            .outerjoin(
                Parent,
                (Parent.series_id == Issue.series_id)
                & (Parent.identity_namespace == provider)
                & (Parent.verification_state == "verified"),
            )
            .outerjoin(
                arc,
                (arc.story_arc_id == chapter.story_arc_id)
                & (arc.source == provider)
                & (arc.external_id == chapter.source_arc_id)
                & (arc.verification_state == "verified"),
            )
            .where(
                chapter.source_kind == "provider",
                chapter.resolution_method.in_(["exact_comicvine_id", "exact_metron_id"]),
                or_(
                    arc.id.is_(None),
                    Link.id.is_(None),
                    Link.external_id.is_distinct_from(chapter.source_issue_id),
                    chapter.source_series_id.is_not(None)
                    & Parent.external_id.is_distinct_from(chapter.source_series_id),
                ),
            )
        ),
    )
    yield (
        "placement",
        "story_arc",
        "A chapter file belongs to another issue. Review Story Arc file synchronization.",
        (
            active.join(StoryArcPlacement, StoryArcPlacement.issue_story_arc_id == chapter.id)
            .join(LibraryFile, LibraryFile.id == StoryArcPlacement.library_file_id)
            .where(
                func.coalesce(LibraryFile.issue_id, LibraryFile.copy_issue_id).is_distinct_from(
                    chapter.issue_id
                )
            )
        ),
    )


async def _missing_references(db: AsyncSession) -> AsyncIterator[tuple[str, int, str]]:
    # Check actual database references only, not remote IDs or historical JSON evidence.
    queries = []
    for table in Base.metadata.tables.values():
        if not table.name.startswith(
            (
                "issue",
                "series",
                "publication_",
                "story_arc",
                "creator",
                "character",
                "library_character",
                "library_file",
                "content_",
                "locg_edition",
                "imprint",
            )
        ):
            continue
        for fk in table.foreign_keys:
            key = fk.parent
            # Source configuration keys are not library record identifiers.
            if key.type.python_type is not int:
                continue
            parent = fk.column.table.alias()
            queries.append(
                select(literal(str(key)), key, literal(fk.column.table.name))
                .where(
                    key.is_not(None),
                    ~select(1).select_from(parent).where(parent.c[fk.column.name] == key).exists(),
                )
                .distinct()
            )
    for batch in batched(queries, 20):
        for column, missing, target in await db.execute(union_all(*batch)):
            yield column, missing, target


def _review(reason: str, kind: str, owner: int, message: str) -> DBCheckPreviewFinding:
    return DBCheckPreviewFinding(
        finding_id=f"relationships-{reason}-{kind}-{owner}",
        check_type="relationships",
        record_type=kind,
        record_id=owner,
        description=message,
        suggested_action="skip",
        allowed_actions=["skip"],
        context={"reason": reason},
    )


async def relationships(db: AsyncSession) -> list[DBCheckPreviewFinding]:
    results = []
    async for column, missing, target in _missing_references(db):
        results.append(
            _review(
                column,
                "reference",
                missing,
                f"{column} points to a missing {target} record. Review database integrity.",
            )
        )
    for reason, kind, message, query in (*_providers(), *_contents(), *_variants(), *_chapters()):
        for owner in await db.scalars(query.distinct()):
            results.append(_review(reason, kind, owner, message))
    choices = await db.execute(
        select(LibraryFile, LibraryFileVariant, IssueVariant.issue_id)
        .join(LibraryFileVariant, LibraryFile.id == LibraryFileVariant.library_file_id)
        .outerjoin(IssueVariant, IssueVariant.id == LibraryFileVariant.variant_id)
    )
    for file, choice, owner in choices:
        if choice.variant_id is None and choice.evidence is None:
            continue
        if (
            choice.placement != placement(file)
            or owner is None
            or owner != (file.copy_issue_id or file.issue_id)
        ):
            results.append(
                _review(
                    "digital_cover",
                    "library_file",
                    file.id,
                    "Review the digital cover selection. It no longer matches this copy.",
                )
            )
    return sorted(results, key=lambda r: r.finding_id)
