"""Bounded, immutable library read set for source-aware refresh."""

from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError
from pullbox.core.featured_names import APPEARANCE_FIELDS
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.publisher_names import PublisherNames
from pullbox.models import Issue, Series
from pullbox.models.config import SystemConfig
from pullbox.models.issue import IssueCoverBrand, IssueSeriesGroup, IssueType
from pullbox.models.metadata_baseline import IssueMetadataBaseline, SeriesMetadataBaseline
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueIdentityEvent,
    SeriesExternalIdentity,
    SeriesIdentityEvent,
)
from pullbox.models.publisher import Imprint, Publisher
from pullbox.models.series import IssueCatalogState
from pullbox.schemas.metadata_issue_arcs import TrackedChapter
from pullbox.schemas.metadata_issue_links import ProviderIssueLink
from pullbox.schemas.metadata_snapshot import ContentRating, MetadataSnapshot, MetadataValues
from pullbox.schemas.metadata_sources import CatalogExcludedIssue
from pullbox.services import locg_editions
from pullbox.services.gcd_unnumbered import (
    EditionWitness,
    ReviewedEdition,
    edition_witnesses,
    reviewed_edition,
)
from pullbox.services.issue_number_consolidation import consolidate
from pullbox.services.issue_reference_pages import issue_pages
from pullbox.services.issue_upc_matching import EditionCode, linked_codes
from pullbox.services.metadata_baselines import (
    MetadataBaselineConflictError,
    accepted_series_groups,
)
from pullbox.services.metadata_catalog_checkpoints import (
    CatalogCheckpoint,
    read_catalog_checkpoints,
)
from pullbox.services.metadata_credits import read_issue_credits
from pullbox.services.metadata_editions import EDITION_FIELDS, accepted_edition, read_editions
from pullbox.services.metadata_imprints import saved_imprint
from pullbox.services.metadata_issue_appearances import accepted_appearances, read_appearances
from pullbox.services.metadata_issue_arc_references import (
    accepted_arc_references,
    read_arc_references,
    read_tracked_chapters,
)
from pullbox.services.metadata_issue_labels import (
    LABEL_FIELDS,
    SERIES_LABEL_FIELDS,
    TITLE_FIELDS,
    accepted_labels,
    read_labels,
    read_title_entries,
)
from pullbox.services.metadata_issue_ratings import accepted_rating, read_ratings
from pullbox.services.metadata_issue_references import accepted_references, read_references
from pullbox.services.metadata_issue_universes import accepted_universes, read_universes
from pullbox.services.metadata_sources import BoundSourcePolicy, read_source_policies
from pullbox.services.publisher_registry import ALIAS_KEY, alias_rules

SERIES_FIELDS = frozenset(
    {
        "title",
        "sort_title",
        "publisher",
        "description",
        "year_start",
        "year_end",
        "series_type",
        "status",
        "issue_count",
        "image_url",
        "volume",
        "language",
        "genres",
    }
)
ISSUE_FIELDS = frozenset(
    {
        "title",
        "description",
        "issue_number_text",
        "cover_date",
        "store_date",
        "page_count",
        "image_url",
        "credits",
    }
)


@dataclass(frozen=True)
class RefreshEntityState:
    local_id: int
    values: MetadataValues
    baseline: MetadataSnapshot | None
    baseline_revision: int
    claims: tuple[tuple[ExternalIdentityRef, IdentityVerificationState | None, int], ...]
    event_id: int
    comicvine_id: int | None
    overrides: frozenset[str] = frozenset()
    # Fetching a detail can populate its address cache during the identity recheck.
    # File approvals independently bind the rendered bytes and the complete read set.
    provider_links: tuple[ProviderIssueLink, ...] = dataclass_field(default=(), compare=False)
    issue_type: IssueType | None = None
    edition: locg_editions.Edition | None = None
    edition_target: int | None = dataclass_field(default=None, compare=False)
    witnesses: tuple[EditionWitness, ...] = ()
    linked_codes: tuple[EditionCode, ...] = ()
    gcd_edition: ReviewedEdition | None = None
    story_genres: tuple[str, ...] = ()
    tracked_chapters: tuple[TrackedChapter, ...] = ()
    # Library-only context must not invalidate existing file synchronization evidence.
    story_keywords: tuple[str, ...] = dataclass_field(
        default=(), compare=False, metadata={"exclude": True}
    )

    @property
    def identities(self) -> tuple[ExternalIdentityRef, ...]:
        return tuple(
            ref for ref, state, _ in self.claims if state is IdentityVerificationState.VERIFIED
        )

    @property
    def file_rating_protected(self) -> bool:
        """Older file-only decisions can be locked solely in the saved baseline."""
        return "age_rating" in self.overrides or bool(
            self.baseline
            and any(o.field == "age_rating" and o.user_override for o in self.baseline.origins)
        )

    @property
    def legacy_rating_protected(self) -> bool:
        rating = self.values.content_rating
        return self.file_rating_protected and not (
            rating and rating.xml_choice and rating.xml_choice == self.values.age_rating
        )

    @property
    def file_rating_notice(self) -> str:
        rating = self.values.age_rating
        return f"Protected file rating: {rating.value if rating else 'blank'}."


@dataclass(frozen=True)
class SeriesRefreshState:
    series: RefreshEntityState
    issues: tuple[RefreshEntityState, ...]
    policies: tuple[BoundSourcePolicy, ...]
    checkpoints: tuple[CatalogCheckpoint, ...] = ()
    catalog_exclusions: tuple[CatalogExcludedIssue, ...] = ()
    publisher_names: PublisherNames = dataclass_field(default_factory=PublisherNames)
    # A display default only. Never project it into issue snapshots or file evidence.
    series_imprint: str | None = None


async def _read_issue_labels(
    session: AsyncSession,
    model: type[IssueCoverBrand] | type[IssueSeriesGroup],
    issue_ids: list[int],
) -> dict[int, list[str]]:
    labels: dict[int, list[str]] = {}
    if issue_ids:
        rows = await session.execute(
            select(model.issue_id, model.name)
            .where(model.issue_id.in_(issue_ids))
            .order_by(model.issue_id, model.position)
        )
        for owner, label in rows:
            labels.setdefault(owner, []).append(label)
    return labels


def _baseline(payload: str | None, kind: MetadataEntityKind) -> MetadataSnapshot | None:
    if payload is None:
        return None
    try:
        snapshot = MetadataSnapshot.model_validate_json(payload)
        if snapshot.entity_kind is not kind:
            raise ValueError("Wrong baseline kind")
        return snapshot
    except ValueError as exc:
        raise MetadataBaselineConflictError(
            "Stored metadata baseline is invalid. Review before refreshing."
        ) from exc


async def read_series_refresh_state(
    session: AsyncSession,
    series_id: int,
    *,
    issue_ids: tuple[int, ...] | None = None,
    allow_partial_catalog: bool = False,
    include_issues: bool = True,
) -> SeriesRefreshState:
    """Capture a catalog or a bounded exact subset using the same value mapping."""
    if allow_partial_catalog and issue_ids is None:
        raise ValueError("Partial catalog reads require an exact bounded issue selection.")
    if issue_ids is not None and (
        not issue_ids
        or len(issue_ids) > 200
        or len(set(issue_ids)) != len(issue_ids)
        or any(
            isinstance(item, bool) or not isinstance(item, int) or item <= 0 for item in issue_ids
        )
    ):
        raise ValueError("Choose between one and 200 distinct positive issue IDs.")
    issue_filter = (
        Issue.series_id == series_id
        if issue_ids is None
        else (Issue.series_id == series_id) & Issue.id.in_(issue_ids)
    )
    row = (
        await session.execute(
            select(
                Series,
                Publisher.name,
                Imprint.name,
                Imprint.publisher_id,
                SeriesMetadataBaseline.revision,
                SeriesMetadataBaseline.snapshot_json,
                select(SystemConfig.value).where(SystemConfig.key == ALIAS_KEY).scalar_subquery(),
            )
            .outerjoin(Publisher, Publisher.id == Series.publisher_id)
            .outerjoin(Imprint, Imprint.id == Series.imprint_id)
            .outerjoin(SeriesMetadataBaseline, SeriesMetadataBaseline.series_id == Series.id)
            .where(Series.id == series_id)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("Series", series_id)
    series, publisher, stored_imprint, imprint_owner, revision, payload, alias_config = row
    publishing = alias_rules(alias_config)
    if series.issue_catalog_state is IssueCatalogState.HYDRATING and not allow_partial_catalog:
        raise ValueError("Initial metadata sync is already in progress.")
    baseline = _baseline(payload, MetadataEntityKind.SERIES)
    series_imprint = None
    imprint: str | None = stored_imprint
    if publisher and stored_imprint and imprint_owner == series.publisher_id:
        imprint = saved_imprint(publishing, publisher, stored_imprint, baseline)
        if imprint:
            series_imprint = publishing.imprint(publisher, imprint)
    values = baseline.values.model_dump() if baseline else {}
    if any(values.get(field) for field in SERIES_LABEL_FIELDS):
        series_labels = await read_labels(session, [series_id], series=True)
        for field in SERIES_LABEL_FIELDS:
            series_names = series_labels.get((series_id, field))
            if tuple(series_names or ()) != accepted_labels(baseline, field):
                raise ValueError(f"{field.capitalize()} changed. Review the series before saving.")
            values[field] = series_names
    values.update(
        title=series.title,
        sort_title=series.sort_title,
        publisher=publisher,
        description=series.description,
        year_start=series.year_start,
        year_end=series.year_end,
        year_start_uncertain=series.year_start_uncertain,
        year_end_uncertain=series.year_end_uncertain,
        volume=series.volume,
        volume_count=series.volume_count,
        language=series.language,
        imprint=imprint,
        country=series.country,
        publication_frequency=series.publication_frequency,
        color=series.color,
        dimensions=series.dimensions,
        paper_stock=series.paper_stock,
        binding=series.binding,
        publication_notes=series.publication_notes,
        series_type=series.series_type.value,
        status=series.status.value,
        issue_count=series.issue_count,
        image_url=series.cover_url,
    )
    claims = tuple(
        (
            ExternalIdentityRef(
                item.identity_namespace, MetadataEntityKind.SERIES, item.external_id
            ),
            item.verification_state,
            item.revision,
        )
        for item in await session.scalars(
            select(SeriesExternalIdentity)
            .where(SeriesExternalIdentity.series_id == series_id)
            .order_by(SeriesExternalIdentity.identity_namespace)
            .execution_options(populate_existing=True)
        )
    )
    event_id = await session.scalar(
        select(func.max(SeriesIdentityEvent.id)).where(SeriesIdentityEvent.series_id == series_id)
    )
    target = None
    if not any(ref.namespace == locg_editions.LOCG for ref, _, _ in claims):
        target = await locg_editions.target(session, series_id, kind=series.series_type)
    parent = RefreshEntityState(
        series_id,
        MetadataValues.model_validate(values),
        baseline,
        revision or 0,
        claims,
        event_id or 0,
        series.comicvine_id,
        frozenset({"status", "year_end"}) if series.status_override else frozenset(),
        edition=target.edition if target else None,
        edition_target=target.issue.id if target and target.issue else None,
    )
    if not include_issues:
        if issue_ids is not None:
            raise ValueError("Series-only reads cannot select issues.")
        return SeriesRefreshState(
            parent,
            (),
            tuple(
                item.model_copy(
                    update={"last_tested_at": None, "last_success_at": None, "last_status": None}
                )
                for item in await read_source_policies(session)
            ),
            publisher_names=publishing,
            series_imprint=series_imprint,
        )
    members = (
        await session.execute(
            select(
                Issue,
                IssueMetadataBaseline.revision,
                IssueMetadataBaseline.snapshot_json,
                Imprint.name,
            )
            .outerjoin(IssueMetadataBaseline, IssueMetadataBaseline.issue_id == Issue.id)
            .outerjoin(Imprint, Issue.imprint_id == Imprint.id)
            .where(issue_filter)
            .order_by(Issue.id)
            .limit(10001)
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(members) > 10000:
        raise ValueError("This series exceeds the bounded refresh limit of 10,000 issues.")
    if issue_ids is not None and {issue.id for issue, _, _, _ in members} != set(issue_ids):
        raise ValueError("Requested issues no longer belong to this series.")
    issue_claims: dict[int, list[tuple[ExternalIdentityRef, IdentityVerificationState, int]]] = {}
    issue_identities = list(
        await session.scalars(
            select(IssueExternalIdentity)
            .join(Issue, Issue.id == IssueExternalIdentity.issue_id)
            .where(issue_filter)
            .order_by(IssueExternalIdentity.identity_namespace)
            .execution_options(populate_existing=True)
        )
    )
    locg_parent = next(
        (ref.external_id for ref in parent.identities if ref.namespace is locg_editions.LOCG), None
    )
    member_edition = None
    gcd_parent = next(
        (ref.external_id for ref in parent.identities if ref.namespace is IdentityNamespace.GCD),
        None,
    )
    gcd_edition = None
    for claim in issue_identities:
        if (
            len(members) == 1
            and gcd_parent
            and claim.identity_namespace is IdentityNamespace.GCD
            and claim.verification_state is IdentityVerificationState.VERIFIED
        ):
            gcd_edition = reviewed_edition(claim, gcd_parent)
        if len(members) == 1 and locg_parent and claim.identity_namespace is locg_editions.LOCG:
            member_edition = await locg_editions.reviewed_printing(
                session, series, claim, locg_parent, members[0][0].issue_number_text
            )
        issue_claims.setdefault(claim.issue_id, []).append(
            (
                ExternalIdentityRef(
                    claim.identity_namespace, MetadataEntityKind.ISSUE, claim.external_id
                ),
                claim.verification_state,
                claim.revision,
            )
        )
    events = dict(
        (
            await session.execute(
                select(IssueIdentityEvent.issue_id, func.max(IssueIdentityEvent.id))
                .join(Issue, Issue.id == IssueIdentityEvent.issue_id)
                .where(issue_filter)
                .group_by(IssueIdentityEvent.issue_id)
            )
        )
        .tuples()
        .all()
    )
    credits = await read_issue_credits(session, [issue.id for issue, _, _, _ in members])
    editions = await read_editions(
        session,
        [
            issue.id
            for issue, _, payload, _ in members
            if payload and any(f'"{key}"' in payload for key in EDITION_FIELDS)
        ],
    )
    brands = await _read_issue_labels(
        session,
        IssueCoverBrand,
        [issue.id for issue, _, payload, _ in members if payload and '"cover_brands"' in payload],
    )
    groups = await _read_issue_labels(
        session,
        IssueSeriesGroup,
        [issue.id for issue, _, payload, _ in members if payload and '"series_groups"' in payload],
    )
    labels = await read_labels(
        session,
        [
            issue.id
            for issue, _, payload, _ in members
            if payload and any(f'"{field}"' in payload for field in LABEL_FIELDS)
        ],
        series=False,
    )
    appearances = await read_appearances(
        session,
        [
            issue.id
            for issue, _, payload, _ in members
            if payload and any(f'"{field}"' in payload for field in APPEARANCE_FIELDS)
        ],
    )
    universes = await read_universes(
        session,
        [issue.id for issue, _, payload, _ in members if payload and '"universes"' in payload],
    )
    member_ids = [issue.id for issue, _, _, _ in members]
    references = await read_references(session, member_ids)
    arc_references = await read_arc_references(session, member_ids)
    chapters = await read_tracked_chapters(session, member_ids)
    title_entries = await read_title_entries(session, member_ids)
    ratings = await read_ratings(session, member_ids)
    # Connection-test timestamps do not affect authority. Everything that can
    # affect provider selection remains part of the read set, including revision.
    policies = tuple(
        item.model_copy(
            update={"last_tested_at": None, "last_success_at": None, "last_status": None}
        )
        for item in await read_source_policies(session)
    )
    pages = await issue_pages(session, parent, issue_identities, policies)
    issues = []
    for issue, issue_revision, issue_payload, issue_imprint in members:
        previous = _baseline(issue_payload, MetadataEntityKind.ISSUE)
        issue_values = previous.values.model_dump() if previous else {}
        imprint = saved_imprint(publishing, publisher, issue_imprint, previous)
        links = tuple(references.get(issue.id, ()))
        if links != accepted_references(previous):
            raise ValueError("Reference links changed. Review the issue before saving.")
        issue_values["web_links"] = links or None
        arcs = tuple(arc_references.get(issue.id, ()))
        if arcs != accepted_arc_references(previous):
            raise ValueError("Embedded story arcs changed. Review the issue before saving.")
        issue_values["story_arcs"] = arcs or None
        score = ratings.get(issue.id)
        if score != accepted_rating(previous):
            raise ValueError("Community rating changed. Review the issue before saving.")
        issue_values["community_rating"] = score.score if score else None
        for field in TITLE_FIELDS:
            titles = tuple(title_entries.get((issue.id, field), ()))
            if titles != accepted_labels(previous, field):
                label = field.replace("_", " ").capitalize()
                raise ValueError(f"{label} changed. Review the issue before saving.")
            issue_values[field] = titles or None
        if previous:
            if (tuple(brands.get(issue.id, ())) or None) != previous.values.cover_brands:
                raise ValueError(
                    "Cover brands no longer match the saved issue. Review before saving."
                )
            if (tuple(groups.get(issue.id, ())) or None) != accepted_series_groups(previous):
                raise ValueError(
                    "Series groups no longer match the saved issue. Review before saving."
                )
            for field in LABEL_FIELDS:
                names = labels.get((issue.id, field))
                if tuple(names or ()) != accepted_labels(previous, field):
                    raise ValueError(
                        f"{field.capitalize()} changed. Review the issue before saving."
                    )
                issue_values[field] = names
            expected = accepted_appearances(previous)
            for field in APPEARANCE_FIELDS:
                rows = appearances.get((issue.id, field), [])
                if rows != expected.get(field, []):
                    raise ValueError(
                        f"{field.capitalize()} changed. Review the issue before saving."
                    )
                if rows:
                    issue_values[field] = tuple(row[1] for row in rows)
            pairs = tuple(universes.get(issue.id, ()))
            if pairs != accepted_universes(previous):
                raise ValueError("Universes changed. Review the issue before saving.")
            issue_values["universes"] = pairs or None
            selected = editions.get(issue.id, {})
            if selected != accepted_edition(previous):
                raise ValueError(
                    "Edition records no longer match the saved issue. Review before saving."
                )
            for key in EDITION_FIELDS:
                issue_values.pop(key, None)
            issue_values.update(selected)
        rating = previous.values.content_rating if previous else None
        if not issue.content_rating:
            rating = None
        elif not rating or (rating.label, rating.normalized) != (
            issue.content_rating,
            issue.age_classification,
        ):
            rating = ContentRating.model_validate(
                {"label": issue.content_rating, "classification": issue.age_classification}
            )
        issue_values.update(
            content_rating=rating,
            title=issue.title,
            description=issue.description,
            description_kind=issue.description_kind,
            notes=issue.notes,
            issue_number_text=issue.effective_issue_number_text,
            alternative_number=issue.alternative_number,
            legacy_number=issue.legacy_number,
            foc_date=issue.foc_date,
            alternate_series=issue.alternate_series,
            alternate_number=issue.alternate_number,
            alternate_count=issue.alternate_count,
            collection_title=issue.collection_title,
            manga_volume=issue.manga_volume,
            black_and_white=issue.black_and_white,
            manga=issue.manga,
            main_character_or_team=issue.main_character_or_team,
            review=issue.review,
            cover_date=issue.release_date,
            publication_date=issue.publication_date,
            indicia_publisher=issue.indicia_publisher,
            imprint=imprint if imprint is not None else issue_values.get("imprint"),
            publication_frequency=issue.publication_frequency,
            cover_brands=brands.get(issue.id),
            series_groups=groups.get(issue.id),
            store_date=issue.store_date,
            page_count=issue.catalog_pages,
            image_url=issue.cover_url,
            credits=credits.get(
                issue.id, () if previous and previous.values.credits is not None else None
            ),
        )
        witnesses: tuple[EditionWitness, ...] = ()
        codes: tuple[EditionCode, ...] = ()
        if (
            len(members) == 1
            and issue.effective_issue_number_text == "1"
            and any(ref.namespace is IdentityNamespace.GCD for ref in parent.identities)
        ):
            if not any(
                ref.namespace is IdentityNamespace.GCD
                for ref, _, _ in issue_claims.get(issue.id, ())
            ):
                linked = await linked_codes(
                    session,
                    series_id,
                    {issue.id: "1"},
                    include_locg=True,
                    edition=parent.edition or member_edition,
                )
                codes = tuple(sorted(linked[issue.id]))
            witnesses = await edition_witnesses(
                session,
                series_id,
                issue.id,
                parent.edition or member_edition,
                {ref.namespace: ref.external_id for ref in parent.identities},
                {
                    ref.namespace: ref.external_id
                    for ref, status, _ in issue_claims.get(issue.id, ())
                    if status is IdentityVerificationState.VERIFIED
                },
            )
        projected, previous = consolidate(MetadataValues.model_validate(issue_values), previous)
        issues.append(
            RefreshEntityState(
                issue.id,
                projected,
                previous,
                issue_revision or 0,
                tuple(issue_claims.get(issue.id, ())),
                events.get(issue.id, 0),
                issue.comicvine_id,
                provider_links=pages.get(issue.id, ()),
                issue_type=issue.issue_type,
                edition=member_edition,
                witnesses=witnesses,
                linked_codes=codes,
                gcd_edition=gcd_edition,
                tracked_chapters=tuple(chapters.get(issue.id, ())),
            )
        )
    from pullbox.services.label_inheritance import story_consensus

    consensus = await story_consensus(session, parent, issues)
    return SeriesRefreshState(
        parent,
        tuple(
            replace(member, story_genres=story.genres, story_keywords=story.keywords)
            if (story := consensus.get(member.local_id))
            else member
            for member in issues
        ),
        policies,
        await read_catalog_checkpoints(session, series_id),
        tuple(CatalogExcludedIssue.model_validate(item) for item in series.catalog_exclusions),
        publisher_names=publishing,
        series_imprint=series_imprint,
    )
