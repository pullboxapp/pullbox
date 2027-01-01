"""Path-free inventory and one reviewed assignment of a registered file."""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from pullbox.api.v2.contracts import Input, Page
from pullbox.core.import_publication import ImportFacts
from pullbox.core.metadata_identity import ExternalIdentityRef, IdentityNamespace
from pullbox.models.library import FileFormat, LibraryFileStorageMode, MatchConfidence
from pullbox.schemas.api_catalog import FileSummary, IssueSummary
from pullbox.schemas.publication import PublicationRead


class RootRecord(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    enabled: bool
    allow_referenced_registrations: bool
    allow_managed_writes: bool


class FilePage(Page):
    root_id: int | None = Field(default=None, ge=1, le=2**31 - 1)
    issue_id: int | None = Field(default=None, ge=1, le=2**31 - 1)
    file_format: FileFormat | None = None
    storage_mode: LibraryFileStorageMode | None = None
    matched: bool | None = None
    q: str | None = Field(default=None, min_length=1, max_length=500)


class LibraryRecord(FileSummary):
    root_id: int
    file_name: str
    size_bytes: int
    parsed_series: str | None
    parsed_number: str | None
    parsed_year: int | None
    parsed_publisher: str | None
    has_comicinfo: bool
    assignment: Literal["primary", "copy", "unmatched"]
    confidence: MatchConfidence
    issue: IssueSummary | None
    revision: str | None


class Document(BaseModel):
    series: str | None
    number: str | None
    year: int | None
    publisher: str | None


class Evidence(BaseModel):
    series: str | None
    number: str | None
    comicinfo: Document | None
    metroninfo: Document | None
    claims: tuple[ExternalIdentityRef, ...]
    releases: tuple[ExternalIdentityRef, ...]
    folder_ids: tuple[ExternalIdentityRef, ...]
    filename_ids: tuple[ExternalIdentityRef, ...]
    editions: dict[str, ImportFacts]


class MatchPreview(BaseModel):
    file: LibraryRecord
    evidence: Evidence
    issue: IssueSummary | None = None
    series_provider_ids: dict[IdentityNamespace, str] = Field(default_factory=dict)
    publisher: str | None = None
    series_year: int | None = None
    publication: PublicationRead | None = None
    ready: bool = False
    problem: str | None = None
    confirmation: str | None = None


type IssueId = Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]


class MatchRequest(Input):
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    issue_id: IssueId | None = None


class ConfirmMatch(Input):
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    issue_id: IssueId
    confirmation: str = Field(min_length=1, max_length=1024)
    confirm: StrictBool

    @model_validator(mode="after")
    def approved(self) -> Self:
        if not self.confirm:
            raise ValueError("Explicit confirmation required")
        return self
