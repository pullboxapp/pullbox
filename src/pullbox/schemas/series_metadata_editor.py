"""Selected series corrections and explicit library/sidecar save scope."""

from typing import Literal, Self, get_args

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, model_validator

from pullbox.schemas.metadata_sources import EditorSelection
from pullbox.schemas.series_publication_titles import (
    SeriesPublicationTitle,
    SeriesPublicationTitles,
)
from pullbox.schemas.series_sidecar import SeriesSidecarTargetRead

type EditableSeriesField = Literal[
    "title",
    "sort_title",
    "publication_titles",
    "publisher",
    "imprint",
    "country",
    "publication_frequency",
    "color",
    "dimensions",
    "paper_stock",
    "binding",
    "publication_binding",
    "publication_type",
    "publication_edition",
    "construction",
    "publishing_format",
    "distribution",
    "publication_notes",
    "genres",
    "keywords",
    "year_start_uncertain",
    "year_end_uncertain",
    "description",
    "year_start",
    "year_end",
    "status",
    "series_type",
    "archive_format",
    "volume",
    "volume_count",
    "language",
]
type SeriesEditorMode = Literal["library_and_sidecars", "library_only"]


class SeriesMetadataEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    action: Literal["set", "clear", "reset", "library", "sidecar"]
    protect_from_refresh: StrictBool | None = Field(default=None, exclude_if=lambda v: v is None)
    value: StrictStr | StrictInt | SeriesPublicationTitles | None = None
    source: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    selection: EditorSelection | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def action_payload(self) -> Self:
        if self.selection is not None and self.action != "set":
            raise ValueError("Only a copied series value can carry a source selection.")
        if self.action == "reset" and self.protect_from_refresh is not None:
            raise ValueError("Reset already removes refresh protection.")
        if self.action == "set":
            if self.value is None or self.source is not None:
                raise ValueError("Set requires a custom value, not a saved source.")
        elif self.value is not None or ((self.action == "sidecar") != (self.source is not None)):
            raise ValueError("Saved source, clear and reset actions do not accept custom values.")
        return self


class SeriesMetadataEditorReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: SeriesEditorMode = "library_and_sidecars"
    apply_volume_to_issues: StrictBool = False
    edits: dict[EditableSeriesField, SeriesMetadataEdit] = Field(
        default_factory=dict, max_length=len(get_args(EditableSeriesField.__value__))
    )


class SeriesMetadataEditorApproval(SeriesMetadataEditorReview):
    review_key: str = Field(pattern=r"^[a-f0-9]{64}$")


class SeriesMetadataEditorRetry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class SeriesMetadataEditorSource(BaseModel):
    token: str
    label: str
    value: str
    proof: str | None = Field(default=None, exclude_if=lambda v: v is None)
    titles: tuple[SeriesPublicationTitle, ...] = Field(default=(), exclude_if=lambda v: not v)


class SeriesMetadataEditorOption(BaseModel):
    value: str
    label: str
    aliases: tuple[str, ...] = Field(default=(), exclude_if=lambda v: not v)


class SeriesMetadataEditorField(BaseModel):
    key: str
    label: str
    current: str
    current_source_label: str | None = None
    proposed: str
    editable: bool = True
    input_type: str = "text"
    title_draft: tuple[SeriesPublicationTitle, ...] = Field(default=(), exclude_if=lambda v: not v)
    overridden: bool = False
    selected: bool = False
    changed: bool = False
    can_clear: bool = True
    reason: str = ""
    options: list[SeriesMetadataEditorOption] = Field(default_factory=list)
    sources: list[SeriesMetadataEditorSource] = Field(default_factory=list)


class SeriesMetadataEditorPreview(BaseModel):
    series_id: int
    mode: SeriesEditorMode
    editor_fields: list[SeriesMetadataEditorField]
    editor_changed: bool
    volume_issue_count: int | None = None
    targets: list[SeriesSidecarTargetRead]
    ready: bool
    library_key: str
    destination_key: str | None
    review_key: str
    warnings: list[str] = Field(default_factory=list)
