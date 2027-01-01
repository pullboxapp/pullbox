"""Canonical descriptive values and their provenance, independent of output format."""

from datetime import date
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

from pullbox.core.catalog_page_count import CatalogPageCount
from pullbox.core.comicinfo_text import (
    ColorFlag,
    MangaFlag,
    descriptive_text,
    selectable_single_line,
)
from pullbox.core.featured_names import APPEARANCE_FIELDS
from pullbox.core.issue_barcodes import BARCODE_HELP, barcode_gtin
from pullbox.core.issue_community_rating import RATING_HELP, shared_score
from pullbox.core.issue_notes import NOTES_LIMIT, safe_notes_prose
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.issue_publication_date import parse_publication_date
from pullbox.core.issue_summary import SummaryType
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.core.metroninfo import MAX_METRONINFO_FIELD_LENGTH
from pullbox.core.publication import PUBLICATION_OPTIONS
from pullbox.core.publication_colors import PublicationColor
from pullbox.schemas.metadata_credits import MetadataCredits
from pullbox.schemas.metadata_issue_arcs import IssueArcList
from pullbox.schemas.metadata_issue_links import IssueWebLinks, ProviderIssueLink
from pullbox.schemas.metadata_issue_prices import IssuePriceList
from pullbox.schemas.metadata_issue_universes import IssueUniverseList
from pullbox.schemas.metadata_labels import (
    CharacterList,
    IssueLabels,
    IssueTextList,
    MetronTitleList,
)
from pullbox.schemas.metadata_sources import (
    AppearanceIds,
    EditorSource,
    MetadataDomain,
    RatingCount,
)
from pullbox.schemas.series_publication_titles import SeriesPublicationTitles

type EmbeddedDocument = Literal["ComicInfo.xml", "MetronInfo.xml"]


class SharedAgeRating(StrEnum):
    """Stored file decision, not necessarily the spelling used in either document."""

    UNKNOWN = "Unknown"
    EVERYONE = "Everyone"
    TEEN = "Teen"
    TEEN_PLUS = "Teen Plus"
    EXPLICIT = "Explicit"
    MATURE = "Mature"
    ADULTS_ONLY = "Adults Only"

    @property
    def labels(self) -> tuple[str | None, str]:
        """ComicInfo 2.0 first, then MetronInfo 1.1."""
        if self in (SharedAgeRating.TEEN_PLUS, SharedAgeRating.EXPLICIT):
            return None, self.value
        if self is SharedAgeRating.MATURE:
            return "Mature 17+", "Mature"
        if self is SharedAgeRating.ADULTS_ONLY:
            return "Adults Only 18+", "Adult"
        return self.value, self.value


EXACT_XML_RATINGS = tuple(item for item in SharedAgeRating if item.labels[0] == item.labels[1])


def paired_rating(
    comicinfo: str | None,
    metroninfo: str | None,
    approved: SharedAgeRating | None,
    content: "ContentRating | None" = None,
) -> bool:
    """Adult is not synonymous with an age threshold without an explicit choice."""
    pair = comicinfo, metroninfo
    if content and (rating := content.file_rating) and rating.labels[0] is None:
        return pair == rating.labels
    return pair == SharedAgeRating.MATURE.labels or (
        approved is not None and pair == approved.labels
    )


class AgeClassification(StrEnum):
    EVERYONE = "Everyone"
    TEEN = "Teen"
    TEEN_PLUS = "Teen Plus"
    MATURE = "Mature"
    ADULTS_ONLY = "Adults Only"
    EXPLICIT = "Explicit"

    @property
    def file_rating(self) -> SharedAgeRating:
        return SharedAgeRating(self.value)


# Only explicit equivalents, not age thresholds inferred from publisher names or numbers.
RATING_ALIASES = {
    **{entry.value.lower(): entry for entry in AgeClassification},
    "rated t": AgeClassification.TEEN,
    "t+": AgeClassification.TEEN_PLUS,
    "teen+": AgeClassification.TEEN_PLUS,
    "rated teen+": AgeClassification.TEEN_PLUS,
    "rated t+": AgeClassification.TEEN_PLUS,
    "rated t+ (teen plus)": AgeClassification.TEEN_PLUS,
    "rated t+ / teen plus": AgeClassification.TEEN_PLUS,
    "t+/ teen plus": AgeClassification.TEEN_PLUS,
    "suggested for mature readers": AgeClassification.MATURE,
    "ages 17+; suggested for mature readers": AgeClassification.MATURE,
    "mature 17+": AgeClassification.MATURE,
    "rated m / mature": AgeClassification.MATURE,
    "rated m (mature)": AgeClassification.MATURE,
    "adults only 18+": AgeClassification.ADULTS_ONLY,
    "adult": AgeClassification.ADULTS_ONLY,
}


class ContentRating(BaseModel):
    """Keep the original wording and bind both optional decisions to that wording."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    label: str = Field(min_length=1, max_length=128)
    classification: AgeClassification | None = None
    xml_choice: SharedAgeRating | None = None

    @field_validator("label")
    @classmethod
    def single_line(cls, label: str) -> str:
        if label != label.strip() or not label.isprintable():
            raise ValueError("Use one printable content rating.")
        return label

    @property
    def normalized(self) -> AgeClassification | None:
        if self.classification is not None:
            return self.classification
        return RATING_ALIASES.get(self.label.lower())

    @property
    def file_rating(self) -> SharedAgeRating | None:
        if self.normalized:
            return self.normalized.file_rating
        return SharedAgeRating.UNKNOWN if self.label.lower() == "unknown" else None


def field_domain(kind: MetadataEntityKind, field: str) -> MetadataDomain:
    if field == "image_url":
        return MetadataDomain.ARTWORK
    if kind is MetadataEntityKind.STORY_ARC:
        return MetadataDomain.STORY_ARCS
    if field == "issue_count":
        return MetadataDomain.ISSUES
    return MetadataDomain.CORE


def selectable_imprint(value: object) -> bool:
    return value is None or (
        isinstance(value, str)
        and 0 < len(value) <= 255
        and value.isprintable()
        and value == value.strip()
    )


MAX_TITLE_LENGTH = 500


class MetadataValues(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str | None = Field(default=None, max_length=MAX_TITLE_LENGTH)
    sort_title: str | None = Field(default=None, max_length=500)
    year_first_published: int | None = Field(
        default=None, strict=True, ge=1, le=9999, exclude_if=lambda v: v is None
    )
    year_first_published_uncertain: bool | None = Field(
        default=None, strict=True, exclude_if=lambda v: v is None
    )
    disambiguation: str | None = Field(default=None, max_length=255, exclude_if=lambda v: v is None)
    arc_notes: str | None = Field(default=None, max_length=20000, exclude_if=lambda v: v is None)
    publication_titles: SeriesPublicationTitles | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    publisher: str | None = Field(default=None, max_length=255)
    description: str | None = Field(default=None, max_length=200000)
    description_kind: SummaryType | None = Field(default=None, exclude_if=lambda v: v is None)
    year_start: int | None = Field(default=None, ge=1, le=9999, strict=True)
    year_end: int | None = Field(default=None, ge=1, le=9999, strict=True)
    year_start_uncertain: bool | None = Field(
        default=None, strict=True, exclude_if=lambda v: v is None
    )
    year_end_uncertain: bool | None = Field(
        default=None, strict=True, exclude_if=lambda v: v is None
    )
    country: str | None = Field(default=None, max_length=255, exclude_if=lambda v: v is None)
    color: str | None = Field(default=None, max_length=255, exclude_if=lambda v: v is None)
    dimensions: str | None = Field(default=None, max_length=255, exclude_if=lambda v: v is None)
    paper_stock: str | None = Field(default=None, max_length=255, exclude_if=lambda v: v is None)
    binding: str | None = Field(default=None, max_length=255, exclude_if=lambda v: v is None)
    publication_binding: str | None = Field(default=None, exclude_if=lambda v: v is None)
    publication_type: str | None = Field(default=None, exclude_if=lambda v: v is None)
    issue_designation: str | None = Field(default=None, exclude_if=lambda v: v is None)
    publication_edition: str | None = Field(default=None, exclude_if=lambda v: v is None)
    distribution: str | None = Field(default=None, exclude_if=lambda v: v is None)
    volume_designation: str | None = Field(default=None, exclude_if=lambda v: v is None)
    volume_number: int | None = Field(
        default=None, strict=True, ge=1, le=999999, exclude_if=lambda v: v is None
    )
    construction: str | None = Field(default=None, exclude_if=lambda v: v is None)
    publishing_format: str | None = Field(default=None, exclude_if=lambda v: v is None)
    publication_notes: str | None = Field(
        default=None, max_length=20000, exclude_if=lambda v: v is None
    )
    volume: str | None = Field(default=None, max_length=100)
    volume_count: int | None = Field(
        default=None, ge=1, le=2**31 - 1, strict=True, exclude_if=lambda v: v is None
    )
    series_type: str | None = Field(default=None, max_length=50)
    # These embedded formats describe publication, not a library classification.
    archive_format: Literal["Limited Series", "Digital Chapter"] | None = None
    status: str | None = Field(default=None, max_length=50)
    language: str | None = Field(default=None, max_length=100)
    issue_count: int | None = Field(default=None, ge=0, le=1000000, strict=True)
    issue_number_text: str | None = Field(default=None, max_length=320)
    cover_date: date | None = None
    publication_date: str | None = Field(
        default=None, max_length=255, exclude_if=lambda v: v is None
    )
    store_date: date | None = None
    foc_date: date | None = Field(default=None, exclude_if=lambda v: v is None)
    legacy_number: str | None = Field(default=None, max_length=255, exclude_if=lambda v: v is None)
    variant_name: str | None = Field(default=None, max_length=255, exclude_if=lambda v: v is None)
    cover_type: str | None = Field(default=None, max_length=255, exclude_if=lambda v: v is None)
    printing: str | None = Field(default=None, max_length=255, exclude_if=lambda v: v is None)
    edition_format: str | None = Field(default=None, max_length=255, exclude_if=lambda v: v is None)
    distributor_sku: str | None = Field(default=None, max_length=40, exclude_if=lambda v: v is None)
    indicia_publisher: str | None = Field(
        default=None, max_length=255, exclude_if=lambda v: v is None
    )
    cover_brands: IssueTextList | None = Field(default=None, exclude_if=lambda v: v is None)
    keywords: IssueTextList | None = Field(default=None, exclude_if=lambda v: v is None)
    publication_frequency: str | None = Field(
        default=None, max_length=255, exclude_if=lambda v: v is None
    )
    page_count: Annotated[int, Field(ge=0, le=1000000, strict=True)] | CatalogPageCount | None = (
        None
    )
    age_rating: SharedAgeRating | None = Field(default=None, exclude_if=lambda v: v is None)
    content_rating: ContentRating | None = Field(default=None, exclude_if=lambda v: v is None)
    community_rating: str | None = Field(default=None, exclude_if=lambda v: v is None)
    tags: IssueLabels | None = Field(default=None, exclude_if=lambda v: v is None)
    story_arcs: IssueArcList | None = Field(default=None, exclude_if=lambda v: v is None)
    imprint: str | None = Field(default=None, max_length=255, exclude_if=lambda v: v is None)
    notes: str | None = Field(default=None, max_length=NOTES_LIMIT, exclude_if=lambda v: v is None)
    review: str | None = Field(default=None, exclude_if=lambda v: v is None)
    main_character_or_team: str | None = Field(default=None, exclude_if=lambda v: v is None)
    series_groups: IssueLabels | None = Field(default=None, exclude_if=lambda v: v is None)
    alternate_series: str | None = Field(default=None, exclude_if=lambda v: v is None)
    alternate_number: str | None = Field(default=None, exclude_if=lambda v: v is None)
    alternative_number: str | None = Field(default=None, exclude_if=lambda v: v is None)
    collection_title: str | None = Field(default=None, exclude_if=lambda v: v is None)
    reprints: MetronTitleList | None = Field(default=None, exclude_if=lambda v: v is None)
    story_titles: MetronTitleList | None = Field(default=None, exclude_if=lambda v: v is None)
    universes: IssueUniverseList | None = Field(default=None, exclude_if=lambda v: v is None)
    prices: IssuePriceList | None = Field(default=None, exclude_if=lambda v: v is None)
    web_links: IssueWebLinks | None = Field(default=None, exclude_if=lambda v: v is None)
    isbn: str | None = Field(default=None, exclude_if=lambda v: v is None)
    upc: str | None = Field(default=None, exclude_if=lambda v: v is None)
    gtin: str | None = Field(default=None, exclude_if=lambda v: v is None)
    manga_volume: str | None = Field(default=None, exclude_if=lambda v: v is None)
    alternate_count: int | None = Field(
        default=None, ge=-1, le=2147483647, strict=True, exclude_if=lambda v: v is None
    )
    cover_color: PublicationColor | None = Field(default=None, exclude_if=lambda v: v is None)
    interior_color: PublicationColor | None = Field(default=None, exclude_if=lambda v: v is None)
    black_and_white: ColorFlag | None = Field(default=None, exclude_if=lambda v: v is None)
    manga: MangaFlag | None = Field(default=None, exclude_if=lambda v: v is None)
    scan_information: str | None = Field(default=None, exclude_if=lambda v: v is None)
    genres: IssueLabels | None = Field(default=None, exclude_if=lambda v: v is None)
    characters: CharacterList | None = Field(default=None, exclude_if=lambda v: v is None)
    teams: IssueTextList | None = Field(default=None, exclude_if=lambda v: v is None)
    locations: IssueTextList | None = Field(default=None, exclude_if=lambda v: v is None)
    image_url: str | None = Field(default=None, max_length=500)
    credits: MetadataCredits | None = None

    @model_validator(mode="after")
    def complete_book_number(self) -> Self:
        if (self.volume_number is None) != (self.volume_designation is None):
            raise ValueError("Set or clear the volume designation and number together.")
        return self

    @field_validator(
        "publication_binding",
        "distribution",
        "volume_designation",
        "construction",
        "publishing_format",
        "publication_type",
        "issue_designation",
        "publication_edition",
    )
    @classmethod
    def publication_choice(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is not None and value not in PUBLICATION_OPTIONS[info.field_name or ""]:
            raise ValueError("Select a recognized publication detail.")
        return value

    @field_validator(
        "country",
        "color",
        "dimensions",
        "paper_stock",
        "binding",
        "indicia_publisher",
        "publication_frequency",
        "legacy_number",
        "variant_name",
        "cover_type",
        "printing",
        "edition_format",
        "distributor_sku",
    )
    @classmethod
    def printed_label(cls, value: str | None) -> str | None:
        if value is not None and (not value.isprintable() or not value or value != value.strip()):
            raise ValueError("Use one printable label without surrounding spaces")
        return value

    @field_validator("publication_date")
    @classmethod
    def valid_publication_date(cls, value: str | None) -> str | None:
        if value is not None:
            parse_publication_date(value)
        return value

    @field_validator("review", "scan_information")
    @classmethod
    def comicinfo_text(cls, value: str | None) -> str | None:
        return descriptive_text(value) if value is not None else None

    @field_validator("isbn", "upc", "gtin")
    @classmethod
    def edition_barcode(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is not None:
            field = str(info.field_name)
            descriptive_text(value)
            if not barcode_gtin(field, value):
                raise ValueError(BARCODE_HELP[field])
        return value

    @field_validator(
        "main_character_or_team", "alternate_series", "alternate_number", "alternative_number"
    )
    @classmethod
    def single_name(cls, value: str | None) -> str | None:
        name = descriptive_text(value) if value is not None else None
        if not selectable_single_line(name):
            raise ValueError("Use one printable name of up to 255 characters.")
        return name

    @field_validator("collection_title", "manga_volume")
    @classmethod
    def metron_edition_text(cls, value: str | None) -> str | None:
        label = descriptive_text(value) if value is not None else None
        if not selectable_single_line(label, limit=MAX_METRONINFO_FIELD_LENGTH):
            raise ValueError("Use one printable line within the MetronInfo field limit.")
        return label

    @field_validator("series_groups")
    @classmethod
    def descriptive_groups(cls, values: tuple[str, ...] | None) -> tuple[str, ...] | None:
        for name in values or ():
            descriptive_text(name)
        return values

    @field_validator("community_rating")
    @classmethod
    def canonical_score(cls, value: str | None) -> str | None:
        if value is not None and (normalized := shared_score(value)) is not None:
            return normalized
        if value is not None:
            raise ValueError(RATING_HELP)
        return None

    @field_validator("notes")
    @classmethod
    def notes_are_prose(cls, value: str | None) -> str | None:
        if value is not None and (
            not value or value.strip() != value or not safe_notes_prose(value)
        ):
            raise ValueError("Notes must contain only descriptive text, without identity markers")
        return value

    @field_validator("imprint")
    @classmethod
    def printable_imprint(cls, value: str | None) -> str | None:
        if not selectable_imprint(value):
            raise ValueError("Use a printable imprint name without surrounding whitespace")
        return value


class PassiveReleaseOrigin(BaseModel):
    """Cached calendar context, not an executable metadata source or issue identity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    locg_series_id: str
    release_ids: tuple[str, ...] = Field(min_length=1, max_length=10000)
    fetched_at: AwareDatetime
    issue_identity: ExternalIdentityRef | None = None
    issue_number_text: str | None = None
    matched_store_date: date | None = None
    match_kind: Literal["exact_issue", "number_date", "locg_primary"] | None = None

    @model_validator(mode="after")
    def exact_release_context(self) -> Self:
        if (
            ExternalIdentityRef(
                IdentityNamespace.LOCG, MetadataEntityKind.SERIES, self.locg_series_id
            ).external_id
            != self.locg_series_id
            or len(set(self.release_ids)) != len(self.release_ids)
            or any(
                ExternalIdentityRef(
                    IdentityNamespace.LOCG, MetadataEntityKind.ISSUE, identifier
                ).external_id
                != identifier
                for identifier in self.release_ids
            )
        ):
            raise ValueError("Passive release provenance requires exact, distinct IDs")
        proof = (
            self.issue_identity,
            self.issue_number_text,
            self.matched_store_date,
            self.match_kind,
        )
        if any(value is not None for value in proof) and (
            any(value is None for value in proof)
            or self.issue_identity is None
            or self.issue_identity.entity_kind is not MetadataEntityKind.ISSUE
            or (self.issue_identity.namespace is IdentityNamespace.LOCG)
            != (self.match_kind == "locg_primary")
            or (
                self.match_kind == "locg_primary"
                and self.release_ids != (self.issue_identity.external_id,)
            )
            or normalize_issue_number_text(self.issue_number_text or "") != self.issue_number_text
        ):
            raise ValueError("Passive issue provenance requires a complete issue proof")
        return self


class RetainedCast(BaseModel):
    """Exact surviving provider rows, not the origin of the new custom list."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    source: Literal["comicvine_api", "gcd_local", "metron_api", "locg"]
    names: CharacterList
    resource_ids: AppearanceIds = ()

    @model_validator(mode="after")
    def validate_ids(self) -> Self:
        known = [key for key in self.resource_ids if key]
        if self.resource_ids and (
            self.source == "locg"
            or len(self.resource_ids) != len(self.names)
            or not known
            or len(set(known)) != len(known)
        ):
            raise ValueError("Retained character IDs must match the surviving names.")
        return self


class FieldOrigin(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str
    domain: MetadataDomain
    source: MetadataSource | None = None
    source_updated_at: AwareDatetime | None = None
    observed_at: AwareDatetime
    user_override: bool = False
    provider_managed: bool = Field(default=False, exclude_if=lambda value: not value)
    story_title_fallback: bool = Field(default=False, exclude_if=lambda value: not value)
    # Evidence for a series publisher choice, never an issue-level cover claim.
    publisher_brands: tuple[str, ...] = Field(default=(), max_length=32, exclude_if=lambda v: not v)
    # A manual choice describes where the value came from, not who controls refresh.
    copied_from: EditorSource | None = Field(default=None, exclude_if=lambda value: value is None)
    pinned_from: Literal["series", "stories"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    rating_count: RatingCount | None = Field(default=None, exclude_if=lambda v: v is None)
    resource_ids: AppearanceIds = Field(default=(), exclude_if=lambda v: not v)
    retained_cast: RetainedCast | None = Field(default=None, exclude_if=lambda v: v is None)
    retained_world_source: Literal["metron_api", "gcd_local"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    derivation: Literal["classification", "lifecycle", "catalog", "normalization"] | None = None
    embedded_documents: tuple[EmbeddedDocument, ...] = ()
    passive_release: PassiveReleaseOrigin | None = None

    @property
    def managed_source(self) -> MetadataSource | None:
        if self.provider_managed and isinstance(self.copied_from, MetadataSource):
            return self.copied_from
        return self.source


class MetadataSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    entity_kind: MetadataEntityKind
    identities: tuple[ExternalIdentityRef, ...]
    values: MetadataValues
    origins: tuple[FieldOrigin, ...] = ()
    observed_identities: tuple[ExternalIdentityRef, ...] = ()
    reference_pages: tuple[ProviderIssueLink, ...] = Field(default=(), exclude_if=lambda v: not v)
    primary_provider: IdentityNamespace | None = Field(default=None, exclude_if=lambda v: v is None)
    diagnostics: tuple[str, ...] = ()

    @property
    def independent_story_titles(self) -> bool:
        # A released override no longer owns the list, but it is still not the issue title.
        return any(
            o.field == "story_titles" and (o.user_override or o.provider_managed)
            for o in self.origins
        )

    @model_validator(mode="after")
    def consistent_provenance(self) -> Self:
        identities: dict[str, ExternalIdentityRef] = {}
        for identity in (*self.identities, *self.observed_identities):
            if identity.entity_kind is not self.entity_kind or (
                identity.namespace in identities and identities[identity.namespace] != identity
            ):
                raise ValueError("Snapshot identities disagree")
            identities[identity.namespace] = identity
        fields = set()
        for origin in self.origins:
            if origin.rating_count is not None and (
                self.entity_kind is not MetadataEntityKind.ISSUE
                or origin.field != "community_rating"
                or origin.copied_from != "MetronInfo.xml"
                or self.values.community_rating is None
            ):
                raise ValueError("Votes must belong to the selected MetronInfo rating.")
            if origin.retained_cast and (
                self.entity_kind != MetadataEntityKind.ISSUE
                or origin.field not in APPEARANCE_FIELDS
                or origin.copied_from
                or origin.source
                or origin.resource_ids
                or not set(origin.retained_cast.names)
                <= set(getattr(self.values, origin.field) or ())
            ):
                raise ValueError("Retained cast evidence must belong to a custom appearance list.")
            if origin.retained_world_source and (
                origin.field != "universes"
                or origin.source
                or origin.copied_from
                or not origin.resource_ids
            ):
                raise ValueError("Retained universe IDs require a custom universe list.")
            if origin.resource_ids:
                known = [key for key in origin.resource_ids if key]
                provider = origin.retained_world_source or origin.copied_from
                if (
                    self.entity_kind != MetadataEntityKind.ISSUE
                    or origin.field not in (*APPEARANCE_FIELDS, "universes")
                    or (origin.field == "universes" and provider == MetadataSource.COMICVINE_API)
                    or provider
                    not in (
                        MetadataSource.COMICVINE_API,
                        MetadataSource.METRON_API,
                        MetadataSource.GCD_LOCAL,
                    )
                    or len(origin.resource_ids) != len(getattr(self.values, origin.field) or ())
                    or not known
                    or len(set(known)) != len(known)
                ):
                    raise ValueError("Appearance identifiers must match their selected list")
            if (
                origin.field not in MetadataValues.model_fields
                or origin.field in fields
                or origin.domain is not field_domain(self.entity_kind, origin.field)
                or (origin.user_override and origin.source is not None)
                or (
                    origin.publisher_brands
                    and (
                        self.entity_kind is not MetadataEntityKind.SERIES
                        or origin.field != "publisher"
                        or origin.source != MetadataSource.GCD_LOCAL
                        or not self.values.publisher
                        or any(
                            not label.strip() or len(label) > 255
                            for label in origin.publisher_brands
                        )
                    )
                )
                or (
                    origin.story_title_fallback
                    and (
                        self.entity_kind is not MetadataEntityKind.ISSUE
                        or origin.field != "title"
                        or not origin.provider_managed
                        or origin.copied_from is None
                    )
                )
                or (
                    origin.pinned_from is not None
                    and (self.entity_kind != MetadataEntityKind.ISSUE or not origin.user_override)
                )
                or (
                    origin.copied_from is not None
                    and not (origin.user_override or origin.provider_managed)
                )
                or (
                    origin.provider_managed
                    and (
                        origin.user_override
                        or origin.source is not None
                        or origin.embedded_documents
                        or origin.passive_release is not None
                        or origin.derivation is not None
                    )
                )
                or (
                    origin.embedded_documents
                    and (
                        len(set(origin.embedded_documents)) != len(origin.embedded_documents)
                        or origin.source is not None
                        or origin.source_updated_at is not None
                        or origin.user_override
                        or origin.derivation is not None
                    )
                )
                or (
                    origin.derivation is not None
                    and (origin.source is not None or origin.user_override)
                )
                or (
                    origin.passive_release is not None
                    and (
                        not self._passive_origin_matches(origin)
                        or origin.source is not None
                        or origin.source_updated_at is not None
                        or origin.user_override
                        or origin.derivation is not None
                        or origin.embedded_documents
                    )
                )
                or (
                    origin.source is not None
                    and not any(
                        identity.namespace is origin.source.identity_namespace
                        for identity in self.identities
                    )
                )
            ):
                raise ValueError("Snapshot field provenance is inconsistent")
            fields.add(origin.field)
        return self

    def _passive_origin_matches(self, origin: FieldOrigin) -> bool:
        proof = origin.passive_release
        assert proof is not None
        if self.entity_kind is MetadataEntityKind.SERIES:
            return (
                proof.issue_identity is None
                and origin.field in {"publisher", "year_start", "volume"}
                and any(
                    identity.namespace is IdentityNamespace.LOCG
                    and identity.external_id == proof.locg_series_id
                    for identity in self.identities
                )
            )
        return (
            self.entity_kind is MetadataEntityKind.ISSUE
            and origin.field == "store_date"
            and proof.issue_identity is not None
            and proof.issue_identity in self.identities
            and proof.issue_number_text == self.values.issue_number_text
            and proof.matched_store_date == self.values.store_date
        )
