"""Approval for writing the current canonical pair to one managed comic."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from pullbox.schemas.issue_metadata_editor import EditorConflictField, IssueMetadataEditorField

type FileMetadataSource = Literal["library", "ComicInfo.xml", "MetronInfo.xml"]
type SharedXmlField = EditorConflictField
type SharedXmlChoices = dict[SharedXmlField, Literal["ComicInfo.xml", "MetronInfo.xml"]]
type FileMetadataField = (
    Literal[
        "series.title",
        "series.sort_title",
        "series.publisher",
        "series.language",
        "series.year_start",
        "series.volume",
        "series.series_type",
        "series.issue_count",
        "issue.title",
        "issue.description",
        "issue.cover_date",
        "issue.store_date",
        "issue.credits",
    ]
    | SharedXmlField
)
type FileMetadataChoices = dict[FileMetadataField, FileMetadataSource]


class DigitalCopyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    primary_id: int = Field(gt=0, lt=2**63)
    file_path: str = Field(min_length=1, max_length=1000)


class FileCoverChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    choice: str = Field(pattern=r"^(unidentified|[1-9][0-9]{0,18})$")


class FileMetadataReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    choices: FileMetadataChoices = Field(default_factory=dict, max_length=22)


class FileMetadataOption(BaseModel):
    source: FileMetadataSource
    value: str
    equivalent_to: FileMetadataSource | None = Field(default=None, exclude_if=lambda v: v is None)
    selectable: bool = True
    credit_removals: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)


class SummaryCleanup(BaseModel):
    summary: str
    notes: str
    retained_url: str | None = None


class FileMetadataConflict(BaseModel):
    key: FileMetadataField | Literal["issue.content_rating"]
    label: str
    options: list[FileMetadataOption]
    selected: FileMetadataSource | None = None
    note: str = ""
    fill_source: Literal["ComicInfo.xml", "MetronInfo.xml"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    combined_value: str | None = Field(default=None, exclude_if=lambda v: v is None)
    suggest_combine: bool = Field(default=False, exclude_if=lambda v: not v)
    summary_cleanup: SummaryCleanup | None = Field(default=None, exclude_if=lambda v: v is None)
    recommended_source: FileMetadataSource | None = Field(
        default=None, exclude_if=lambda v: v is None
    )


class FileMetadataChange(BaseModel):
    document: str
    field: str
    before: str | None
    after: str | None


class ProviderIdDifference(BaseModel):
    namespace: str
    entity: Literal["series", "issue"]
    embedded: str
    linked: str | None
    parent: str | None
    correctable: bool = False
    removable: bool = False
    primary: bool = False


class PublisherIdRemoval(BaseModel):
    """A server-derived change to one MetronInfo publisher, never a provider link."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    id: str = Field(pattern=r"^[1-9][0-9]{0,18}$")
    brand: str = Field(min_length=1, max_length=255)
    publisher: str = Field(min_length=1, max_length=255)


class ComicInfoDifference(BaseModel):
    field: str
    root: str
    nested: str


class ComicInfoWriterLists(BaseModel):
    field: Literal["Writer"] = "Writer"
    first: str
    second: str
    combine: str


class ComicInfoCopies(BaseModel):
    digest: str
    nested_path: str | None = None
    additions: list[str]
    conflicts: list[ComicInfoDifference] | list[ComicInfoWriterLists]


class FileRatingResult(BaseModel):
    comicinfo: str | None
    metroninfo: str | None
    protected: bool


class FileScalarResult(BaseModel):
    library: str | None
    comicinfo: str | None
    metroninfo: str | None


class FileMetadataPreview(BaseModel):
    optional_summary: FileMetadataConflict | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    scalar_results: dict[str, FileScalarResult] = Field(
        default_factory=dict, exclude_if=lambda v: not v
    )
    comicinfo_copies: ComicInfoCopies | None = Field(default=None, exclude_if=lambda v: v is None)
    credit_additions: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    verified_credit_additions: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    credit_removals: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    verified_repair: Literal["summary_note", "mature_rating", "embedded_rating"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    publisher_id_removal: PublisherIdRemoval | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    provider_ids: list[ProviderIdDifference] = Field(
        default_factory=list, exclude_if=lambda v: not v
    )
    file_page_count: int | None = Field(default=None, gt=0, exclude_if=lambda v: v is None)
    rating_result: FileRatingResult | None = Field(default=None, exclude_if=lambda v: v is None)
    rating_confirmation: (
        Literal["Adults Only", "Remove ComicInfo rating", "Clear ratings"] | None
    ) = Field(default=None, exclude_if=lambda v: v is None)
    file_id: int
    file_name: str
    documents: tuple[str, str] = ("ComicInfo.xml", "MetronInfo.xml")
    changes: list[FileMetadataChange]
    review_key: str
    unchanged: bool
    ready: bool = True
    conflicts: list[FileMetadataConflict] = Field(default_factory=list)
    converts_to_cbz: bool = False
    editor_fields: list[IssueMetadataEditorField] = Field(default_factory=list)
    editor_changed: bool = False
    editor_file_revision: str | None = Field(default=None, exclude_if=lambda v: v is None)
    editor_direct_save: bool | None = Field(default=None, exclude_if=lambda v: v is None)


class FileMetadataApproval(FileMetadataReview):
    review_key: str = Field(pattern=r"^[a-f0-9]{64}$")


class DownloadMetadataPreview(FileMetadataPreview):
    expanded_bytes: int
    limit_bytes: int


class DownloadMetadataApproval(FileMetadataApproval):
    expanded_bytes: int = Field(strict=True, gt=0, lt=2**63)
    limit_bytes: int = Field(strict=True, gt=0, lt=2**63)
