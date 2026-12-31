"""Bounded descriptive edits; identifiers and series-wide values are not editable."""

from typing import Annotated, Literal, Self, get_args

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from pullbox.core.comicinfo_text import FLAG_CHOICES
from pullbox.core.issue_summary import SummaryType
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.publication import INHERITABLE_PUBLICATION_FIELDS
from pullbox.core.publication_colors import COLOR_OPTIONS
from pullbox.core.publication_stock import STOCK_OPTIONS
from pullbox.schemas.issue_characters import CharacterAssignments, CharacterOptions
from pullbox.schemas.issue_subjects import SubjectAssignments, SubjectOptions
from pullbox.schemas.metadata_credits import CreatorAssignments, CreatorOptions
from pullbox.schemas.metadata_issue_arcs import IssueArcEntry, IssueArcList
from pullbox.schemas.metadata_issue_links import IssueWebLink, IssueWebLinks, ProviderIssueLink
from pullbox.schemas.metadata_issue_prices import IssuePriceEntry, IssuePriceList
from pullbox.schemas.metadata_issue_universes import (
    UNIVERSE_LIST,
    IssueUniverseEntry,
    IssueUniverseList,
)
from pullbox.schemas.metadata_snapshot import RATING_ALIASES, AgeClassification, SharedAgeRating
from pullbox.schemas.metadata_sources import (
    EditorSelection,
    FeaturedChoice,
    RatingCount,
    StructuredRows,
)

type EditorConflictField = Literal[
    "xml.Web",
    "xml.ISBN",
    "xml.UPC",
    "xml.GTIN",
    "xml.Prices",
    "xml.Stories",
    "xml.Universes",
    "xml.Reprints",
    "xml.CollectionTitle",
    "xml.MangaVolume",
    "xml.AlternateSeries",
    "xml.AlternateNumber",
    "xml.AlternateCount",
    "xml.AlternativeNumber",
    "xml.MainCharacterOrTeam",
    "xml.SeriesGroup",
    "xml.BlackAndWhite",
    "xml.Manga",
    "xml.Review",
    "xml.ScanInformation",
    "xml.CommunityRating",
    "xml.Notes",
    "xml.AgeRating",
    "xml.Imprint",
    "xml.Tags",
    "xml.Genre",
    "xml.Characters",
    "xml.Teams",
    "xml.Locations",
    "xml.StoryArc",
]

type EditableIssueField = Literal[
    "web_links",
    "isbn",
    "upc",
    "gtin",
    "prices",
    "story_titles",
    "universes",
    "reprints",
    "collection_title",
    "manga_volume",
    "alternate_series",
    "alternate_number",
    "alternate_count",
    "alternative_number",
    "main_character_or_team",
    "series_groups",
    "black_and_white",
    "manga",
    "review",
    "scan_information",
    "community_rating",
    "notes",
    "title",
    "description",
    "description_kind",
    "cover_date",
    "publication_date",
    "indicia_publisher",
    "publication_frequency",
    "cover_brands",
    "keywords",
    "foc_date",
    "variant_name",
    "cover_type",
    "printing",
    "edition_format",
    "cover_color",
    "interior_color",
    "distribution",
    "volume_designation",
    "volume_number",
    "dimensions",
    "paper_stock",
    "publication_binding",
    "publication_type",
    "issue_designation",
    "publishing_format",
    "publication_edition",
    "construction",
    "distributor_sku",
    "store_date",
    "page_count",
    "content_rating",
    "credits",
    "age_rating",
    "imprint",
    "tags",
    "genres",
    "characters",
    "teams",
    "locations",
    "story_arcs",
]
type EditorXmlField = Literal[
    "credits",
    "web_links",
    "isbn",
    "upc",
    "gtin",
    "prices",
    "story_titles",
    "universes",
    "reprints",
    "collection_title",
    "manga_volume",
    "alternate_series",
    "alternate_number",
    "alternate_count",
    "alternative_number",
    "main_character_or_team",
    "series_groups",
    "black_and_white",
    "manga",
    "review",
    "scan_information",
    "community_rating",
    "notes",
    "age_rating",
    "imprint",
    "tags",
    "genres",
    "characters",
    "teams",
    "locations",
    "story_arcs",
]
# The managed Issue editor leaves these file labels alone. Explicit file reviews
# and recovery still understand them, including older saved requests.
HIDDEN_ISSUE_XML_FIELDS: frozenset[EditorXmlField] = frozenset(
    {"series_groups", "collection_title", "tags", "manga", "manga_volume", "main_character_or_team"}
)
EDITOR_XML_FIELDS: dict[EditorXmlField, EditorConflictField] = {
    "web_links": "xml.Web",
    "isbn": "xml.ISBN",
    "upc": "xml.UPC",
    "gtin": "xml.GTIN",
    "prices": "xml.Prices",
    "story_titles": "xml.Stories",
    "universes": "xml.Universes",
    "reprints": "xml.Reprints",
    "collection_title": "xml.CollectionTitle",
    "manga_volume": "xml.MangaVolume",
    "alternate_series": "xml.AlternateSeries",
    "alternate_number": "xml.AlternateNumber",
    "alternate_count": "xml.AlternateCount",
    "alternative_number": "xml.AlternativeNumber",
    "main_character_or_team": "xml.MainCharacterOrTeam",
    "series_groups": "xml.SeriesGroup",
    "black_and_white": "xml.BlackAndWhite",
    "manga": "xml.Manga",
    "review": "xml.Review",
    "scan_information": "xml.ScanInformation",
    "community_rating": "xml.CommunityRating",
    "notes": "xml.Notes",
    "age_rating": "xml.AgeRating",
    "imprint": "xml.Imprint",
    "tags": "xml.Tags",
    "genres": "xml.Genre",
    "characters": "xml.Characters",
    "teams": "xml.Teams",
    "locations": "xml.Locations",
    "story_arcs": "xml.StoryArc",
}


LIBRARY_ONLY_FIELDS = (
    "page_count",
    "description_kind",
    "publication_date",
    "indicia_publisher",
    "cover_brands",
    "publication_frequency",
    "keywords",
    "foc_date",
    "variant_name",
    "cover_type",
    "printing",
    "edition_format",
    "cover_color",
    "interior_color",
    "distribution",
    "volume_designation",
    "volume_number",
    "dimensions",
    "paper_stock",
    "publication_binding",
    "publication_type",
    "issue_designation",
    "publishing_format",
    "publication_edition",
    "construction",
    "distributor_sku",
)

LIBRARY_ISSUE_FIELDS = (
    "title",
    "alternative_number",
    "series_groups",
    "genres",
    "tags",
    "alternate_series",
    "alternate_number",
    "alternate_count",
    "collection_title",
    "manga_volume",
    "black_and_white",
    "manga",
    "description",
    "notes",
    "main_character_or_team",
    "review",
    "cover_date",
    *LIBRARY_ONLY_FIELDS,
    "imprint",
    "store_date",
    "credits",
    "content_rating",
    "isbn",
    "upc",
    "gtin",
    "prices",
)


# These are stored in the issue baseline. They require explicit file review;
# they are not additional automatic sync or direct-write permissions.
STRUCTURED_ISSUE_FIELDS = ("web_links", "universes", "story_arcs")
ISSUE_EDITOR_FIELDS = (
    *LIBRARY_ISSUE_FIELDS,
    "scan_information",
    "community_rating",
    "characters",
    "teams",
    "locations",
    "reprints",
    "story_titles",
    *STRUCTURED_ISSUE_FIELDS,
)


class IssueNumberConflict(BaseModel):
    alternative: str | None
    legacy: str | None
    alternative_locked: bool
    legacy_locked: bool
    legacy_selectable: bool


class IssueNumberResolution(BaseModel):
    model_config = ConfigDict(extra="forbid")

    library_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    number_choice: Literal["alternative", "legacy"]


class IssueLibraryRead(BaseModel):
    subject_options: dict[str, SubjectOptions] = Field(
        default_factory=dict, exclude_if=lambda v: not v
    )
    creator_options: CreatorOptions | None = Field(default=None, exclude_if=lambda v: v is None)
    character_options: CharacterOptions | None = Field(default=None, exclude_if=lambda v: v is None)
    arc_totals: dict[str, int] = Field(default_factory=dict)
    inherited_arcs: bool = False
    number_conflict: IssueNumberConflict | None = None
    summary_legacy_number: str | None = Field(default=None, exclude_if=lambda v: v is None)
    comicinfo_colors: dict[str, str] = Field(default_factory=dict)
    publication_options: dict[str, dict[str, str]] = Field(default_factory=dict)
    publication_notes: dict[str, str] = Field(default_factory=dict)
    inherited_values: dict[str, str] = Field(default_factory=dict, exclude_if=lambda v: not v)
    inherited_codes: dict[str, str] = Field(default_factory=dict, exclude_if=lambda v: not v)
    inherited_genre_source: str | None = Field(default=None, exclude_if=lambda v: v is None)
    inherited_keyword_source: str | None = Field(default=None, exclude_if=lambda v: v is None)
    provider_links: tuple[ProviderIssueLink, ...] = ()
    primary_provider: IdentityNamespace | None = None
    community_rating_count: RatingCount | None = Field(default=None, exclude_if=lambda v: v is None)
    structured: dict[str, StructuredRows] = Field(default_factory=dict)
    revision: str
    flag_choices: dict[str, tuple[str, ...]] = Field(
        default_factory=lambda: {**FLAG_CHOICES, "description_kind": tuple(SummaryType)}
    )
    rating_aliases: dict[str, AgeClassification] = Field(
        default_factory=lambda: dict(RATING_ALIASES)
    )
    classification_labels: dict[SharedAgeRating, tuple[str | None, str]] = Field(
        default_factory=lambda: {entry: entry.labels for entry in SharedAgeRating}
    )
    age_classification: AgeClassification | None = None
    confirmed_classification: AgeClassification | None = None
    xml_rating_choice: SharedAgeRating | None = None
    values: dict[str, str]
    source_labels: dict[str, str]
    protected_fields: list[str]


class IssueMetadataEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    billing: CreatorAssignments | None = Field(default=None, exclude_if=lambda v: v is None)
    cast: CharacterAssignments | None = Field(default=None, exclude_if=lambda v: v is None)
    subjects: SubjectAssignments | None = Field(default=None, exclude_if=lambda v: v is None)

    primary_provider: IdentityNamespace | Literal["auto"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )

    # Omission preserves both the legacy protection policy and saved review hashes.
    protect: StrictBool | None = Field(default=None, exclude_if=lambda value: value is None)
    pin_inherited: StrictBool = Field(default=False, exclude_if=lambda v: not v)
    selection: EditorSelection | None = Field(default=None, exclude_if=lambda v: v is None)
    classification: AgeClassification | Literal["auto"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )

    source: Literal[
        "library", "ComicInfo.xml", "MetronInfo.xml", "custom", "clear", "reset", "isbn", "upc"
    ]
    value: (
        Annotated[str, Field(max_length=200000)]
        | IssueArcList
        | IssueUniverseList
        | IssuePriceList
        | IssueWebLinks
        | None
    ) = None

    @model_validator(mode="after")
    def explicit_custom_value(self) -> Self:
        if self.pin_inherited and not (
            self.source == "custom"
            and self.protect
            and isinstance(self.value, str)
            and self.selection is None
        ):
            raise ValueError("Only the displayed inherited value can be locked.")
        if self.selection is not None and (self.source != "custom" or self.protect is None):
            raise ValueError("Only a copied issue value can carry a source selection.")
        if (self.source == "custom") != (self.value is not None):
            raise ValueError("Only a custom correction accepts a value. Use Clear to remove one.")
        return self


class IssueMetadataEditorReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmed_rating: Literal["Adults Only", "Remove ComicInfo rating", "Clear ratings"] | None = (
        Field(default=None, exclude_if=lambda v: v is None)
    )

    library_revision: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$", exclude_if=lambda value: value is None
    )

    edits: dict[EditableIssueField, IssueMetadataEdit] = Field(
        default_factory=dict, max_length=len(get_args(EditableIssueField.__value__))
    )

    @field_validator("edits", mode="before")
    @classmethod
    def bind_universe_rows(cls, edits: object) -> object:
        # A name-only row also fits an arc. Select the schema by field, not by guessing its shape.
        if (
            isinstance(edits, dict)
            and isinstance(edit := edits.get("universes"), dict)
            and edit.get("source") == "custom"
        ):
            rows = UNIVERSE_LIST.validate_python(edit.get("value"))
            return {**edits, "universes": {**edit, "value": rows}}
        return edits

    @model_validator(mode="after")
    def matching_input_types(self) -> Self:
        designation = self.edits.get("volume_designation")
        number = self.edits.get("volume_number")
        if (designation or number) and (
            not designation
            or not number
            or designation.protect != number.protect
            or (designation.source == "clear") != (number.source == "clear")
        ):
            raise ValueError("Set, clear and protect the volume designation and number together.")
        if "interior_color" in self.edits and "black_and_white" in self.edits:
            raise ValueError("Choose the interior color only once.")
        if (
            self.library_revision
            and "age_rating" in self.edits
            and not (
                isinstance(self, ManagedIssueReview)
                and self.file_revision
                and "content_rating" not in self.edits
            )
        ):
            raise ValueError("Choose an age classification, not a separate XML rating.")
        if self.confirmed_rating and "content_rating" not in self.edits:
            raise ValueError("Confirm the mapping only with a content rating edit.")
        for field, edit in self.edits.items():
            if edit.subjects and (
                field not in ("teams", "locations", "universes")
                or edit.source != "custom"
                or edit.protect is None
                or not self.library_revision
                or edit.selection
                or edit.pin_inherited
            ):
                raise ValueError("Confirm identities only on manually edited issue appearances.")
            if edit.cast is not None and (
                field != "characters"
                or edit.source != "custom"
                or edit.selection is not None
                or edit.protect is None
                or not self.library_revision
                or not isinstance(edit.value, str)
            ):
                raise ValueError("Assign profiles only when editing issue characters.")
            if edit.billing is not None and (
                field != "credits"
                or edit.source != "custom"
                or edit.selection is not None
                or edit.protect is None
                or not self.library_revision
            ):
                raise ValueError("Assign profiles only when editing creator credits.")
            if edit.pin_inherited and field not in {
                *INHERITABLE_PUBLICATION_FIELDS,
                *COLOR_OPTIONS,
                *STOCK_OPTIONS,
                "dimensions",
                "imprint",
                "genres",
                "keywords",
            }:
                raise ValueError("This field cannot inherit a value.")
            if edit.primary_provider is not None and (field != "web_links" or edit.protect is None):
                raise ValueError("Choose a verified provider only for issue references.")
            if field in ("content_rating", *LIBRARY_ONLY_FIELDS) and edit.protect is None:
                raise ValueError("A library revision and protection choice are required.")
            if edit.classification is not None and (
                field != "content_rating" or edit.source == "clear"
            ):
                raise ValueError("Only a non-empty content rating can be classified.")
            if edit.protect is not None and (
                field not in (*ISSUE_EDITOR_FIELDS, "age_rating")
                or not self.library_revision
                or edit.source not in {"custom", "clear", "library", "reset"}
                or (edit.source == "reset" and edit.protect)
            ):
                raise ValueError("Invalid refresh protection for this field.")
            if edit.source in ("isbn", "upc") and field != "gtin":
                raise ValueError("Only the ComicInfo barcode can use a Metron ISBN or UPC.")
            if edit.source != "custom":
                continue
            if field == "web_links":
                if not isinstance(edit.value, tuple) or not isinstance(edit.value[0], IssueWebLink):
                    raise ValueError("Enter reference links and an optional primary designation.")
            elif field == "prices":
                if edit.protect is not None and isinstance(edit.value, str):
                    continue
                if (
                    not isinstance(edit.value, tuple)
                    or not isinstance(edit.value[0], IssuePriceEntry)
                    or edit.protect is not None
                    or any(not p.country or p.currency for p in edit.value)
                ):
                    raise ValueError(
                        "Enter the two-letter country code and decimal amount for each price"
                    )
            elif field == "universes":
                if not isinstance(edit.value, tuple) or not isinstance(
                    edit.value[0], IssueUniverseEntry
                ):
                    raise ValueError("Enter universe names and optional designations as pairs")
            elif field == "story_arcs":
                if not isinstance(edit.value, tuple) or not isinstance(
                    edit.value[0], IssueArcEntry
                ):
                    raise ValueError("Enter arc names and optional positive positions as pairs")
            elif isinstance(edit.value, tuple):
                raise ValueError("This field accepts a text correction, not a list of entries")
        return self

    @property
    def subject_assignments(self) -> dict[str, SubjectAssignments]:
        return {k: e.subjects for k, e in self.edits.items() if e.subjects}

    @property
    def reviewed_xml_fields(self) -> frozenset[EditorXmlField]:
        fields = frozenset(
            field
            for field in EDITOR_XML_FIELDS
            if field in self.edits
            and self.edits[field].source != "reset"
            and not (
                field == "web_links"
                and self.edits[field].primary_provider is not None
                and self.edits[field].source == "library"
            )
        )
        # Credits use the ordinary issue conflict row, not a separate XML conflict.
        if (edit := self.edits.get("credits")) is not None and edit.source != "reset":
            return fields | {"credits"}
        return fields


class ComicInfoMerge(BaseModel):
    """Only source selectors travel in the job. The original XML comes from the CBZ."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    choices: dict[
        Annotated[str, Field(pattern=r"^[A-Za-z]{1,40}$")],
        Literal["root", "nested", "first", "second", "combine"],
    ] = Field(max_length=48)


# Preserve the existing journal representation: true means a verified replacement.
type IdentityWrite = StrictBool | Literal["remove"]


class ManagedIssueReview(IssueMetadataEditorReview):
    """Only the issue page may combine file sync and scoped, inspected series choices."""

    file_revision: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$", exclude_if=lambda v: v is None
    )
    series_choices: dict[
        Literal[
            "series.title",
            "series.sort_title",
            "series.publisher",
            "series.language",
            "series.year_start",
            "series.volume",
            "series.series_type",
            "series.issue_count",
        ],
        Literal["library", "ComicInfo.xml", "MetronInfo.xml"],
    ] = Field(default_factory=dict, exclude_if=lambda v: not v)
    sync_file: StrictBool = Field(default=False, exclude_if=lambda v: not v)
    comicinfo_merge: ComicInfoMerge | None = Field(default=None, exclude_if=lambda v: v is None)
    correct_provider_id: StrictBool = Field(default=False, exclude_if=lambda v: not v)
    remove_provider_id: StrictBool = Field(default=False, exclude_if=lambda v: not v)
    confirmed_publisher_id: str | None = Field(
        default=None, pattern=r"^[1-9][0-9]{0,18}$", exclude_if=lambda v: v is None
    )

    @property
    def identity_write(self) -> IdentityWrite:
        return "remove" if self.remove_provider_id else self.correct_provider_id

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        if self.comicinfo_merge and (
            not self.library_revision
            or self.identity_write
            or isinstance(self, RefreshedIssueReview)
            or ((self.edits or self.sync_file or self.series_choices) and not self.file_revision)
        ):
            raise ValueError("Review the conflicting ComicInfo values before editing this comic.")
        if self.confirmed_publisher_id and "series.publisher" not in self.series_choices:
            raise ValueError("Choose the publisher before confirming a publisher ID removal.")
        if self.identity_write and (
            not self.sync_file
            or (self.correct_provider_id and self.remove_provider_id)
            or self.series_choices
            or self.confirmed_rating
            or isinstance(self, RefreshedIssueReview)
        ):
            raise ValueError("Provider ID corrections require a separate, reviewed file change.")
        if (self.sync_file or self.series_choices) and not (
            self.library_revision and self.file_revision
        ):
            raise ValueError("Review the current library and file before choosing series values.")
        if self.sync_file and self.edits:
            raise ValueError("Sync applies only when no issue fields were edited.")
        return self


class RefreshedIssueReview(ManagedIssueReview):
    """Internal queue receipt. The public editor cannot supply these fields."""

    refreshed_fields: tuple[str, ...] = Field(min_length=1)
    sync_file: Literal[True] = True


class IssueMetadataEditorApproval(ManagedIssueReview):
    review_key: str = Field(pattern=r"^[a-f0-9]{64}$")
    request_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


class IssueMetadataEditorOption(BaseModel):
    rating_count: RatingCount | None = Field(default=None, exclude_if=lambda v: v is None)
    rows: StructuredRows | None = Field(default=None, exclude_if=lambda v: v is None)
    source: str
    value: str
    proof: str | None = Field(default=None, exclude_if=lambda v: v is None)
    selectable: bool = True


class IssueMetadataEditorField(BaseModel):
    key: str
    label: str
    current: str
    current_source_label: str | None = None
    proposed: str
    editable: bool = False
    reason: str = ""
    input_type: Literal[
        "text", "textarea", "date", "number", "credits", "arcs", "universes", "prices", "links"
    ] = "text"
    arc_draft: tuple[IssueArcEntry, ...] = ()
    universe_draft: tuple[IssueUniverseEntry, ...] = Field(default=(), exclude_if=lambda v: not v)
    price_draft: tuple[IssuePriceEntry, ...] = Field(default=(), exclude_if=lambda v: not v)
    link_draft: tuple[IssueWebLink, ...] = Field(default=(), exclude_if=lambda v: not v)
    primary_link_locked: bool = Field(default=False, exclude_if=lambda v: not v)
    reset_only: bool = Field(default=False, exclude_if=lambda v: not v)
    allowed_values: tuple[str, ...] = ()
    supported_credit_roles: tuple[str, ...] = Field(default=(), exclude_if=lambda v: not v)
    options: list[IssueMetadataEditorOption] = Field(default_factory=list)
    featured_choices: tuple[FeaturedChoice, ...] = Field(default=(), exclude_if=lambda v: not v)
    overridden: bool = False
    differs: bool = False
    selected: bool = False
    origin: str = ""
    xml_conflict_key: str | None = None
