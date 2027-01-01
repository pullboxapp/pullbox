"""API v2 separates saved membership, provider observations and per-copy decisions."""

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from pullbox.core.content_classification import LocgKind
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models.issue import IssueStatus
from pullbox.schemas.api_catalog import FileSummary
from pullbox.schemas.issue import CreatorIssueCredit


class Byline(BaseModel):
    credited_as: str
    role: str
    scope: str


class CreatorBilling(BaseModel):
    profile_id: int | None
    credits: list[Byline]
    review: bool


class SavedCharacter(BaseModel):
    name: str
    profile_id: int | None
    roles: list[str]
    stale: bool


class ProfileIdentity(BaseModel):
    id: int
    provider: IdentityNamespace
    external_id: str
    name: str


class CharacterIdentity(ProfileIdentity):
    source: str
    universe_id: str | None = None


class CreatorDetail(BaseModel):
    id: int
    identities: list[ProfileIdentity]
    name: str
    name_source: str
    aliases: list[str]
    biography: str | None
    biography_source: str | None


class CharacterDetail(BaseModel):
    id: int
    identities: list[CharacterIdentity]
    name: str
    alternate_name: str | None
    description: str | None
    aliases: list[str]
    universes: list[str]
    field_sources: dict[str, str]


class SubjectDetail(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    kind: str
    name: str
    source: str | None
    external_id: str | None
    universe_id: str | None
    designation: str | None
    disambiguation: str | None


class LinkedIssue(BaseModel):
    model_config = ConfigDict(from_attributes=True, validate_by_name=True)
    id: int
    series_id: int
    series_title: str
    series_year: int | None
    number: str = Field(validation_alias="issue_number_text")
    title: str | None
    cover_date: date | None = Field(validation_alias="release_date")
    status: IssueStatus
    has_file: bool


class CreatorIssue(LinkedIssue):
    roles: list[str]
    creator_ids: list[int]
    credits: list[CreatorIssueCredit]


class CharacterIssue(LinkedIssue):
    saved_names: list[str]
    roles: list[str]
    character_ids: list[int]
    appearance_count: int
    supplemental_count: int


class SubjectIssue(LinkedIssue):
    saved_names: list[str]


class EntryCredit(BaseModel):
    profile_id: int | None = None
    external_id: str | None
    name: str | None
    credited_as: str | None
    role: str
    uncertain: bool | None


class EntryAppearance(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    kind: str
    name: str
    alternate_name: str | None
    external_id: str = Field(validation_alias="resource_external_id")
    role: str | None
    designation: str | None
    universe_external_id: str | None
    profile_id: int | None = None
    is_flashback: bool | None
    is_origin: bool | None


class ArcReference(BaseModel):
    name: str | None
    external_id: str | None


class ReprintReference(BaseModel):
    direction: str
    issue_external_id: str | None
    story_external_id: str | None


class ContentEntry(BaseModel):
    id: int
    source: str
    external_id: str
    sequence: int
    kind: LocgKind
    type: str
    inferred_story: bool
    title: str | None
    title_inferred: bool
    feature: str | None
    synopsis: str | None
    page_count_thousandths: int | None
    page_count_uncertain: bool
    genres: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    credits: list[EntryCredit] = Field(default_factory=list)
    appearances: list[EntryAppearance] = Field(default_factory=list)
    story_arcs: list[ArcReference] = Field(default_factory=list)
    reprints: list[ReprintReference] = Field(default_factory=list)


class CoverProvider(BaseModel):
    provider: IdentityNamespace
    external_id: str | None


class CoverObservation(CoverProvider):
    source: str
    name: str
    designation: str | None
    has_image_reference: bool


class CoverIdentifier(BaseModel):
    scheme: str
    normalized: str
    supplement: str | None
    sources: list[str]
    confidence: str


class CoverByline(BaseModel):
    profile_id: int
    source: str
    role: str
    name: str


class CatalogCover(BaseModel):
    id: int
    name: str
    primary: bool
    category: str
    designation: str | None = None
    printing: int | None = None
    is_reprint: bool
    ratio: str | None = None
    finish: str | None = None
    treatment: str | None = None
    providers: list[CoverProvider]
    listings: list[CoverObservation]
    identifiers: list[CoverIdentifier]
    credits: list[CoverByline]


class DigitalCopy(FileSummary):
    primary: bool
    cover_status: Literal["manual", "unidentified", "review"]
    variant_id: int | None
    variant_name: str | None
    printing: int | None
    is_reprint: bool | None
