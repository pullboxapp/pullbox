"""Independent publication attributes. Null means unknown, not Standard."""

from pydantic import BaseModel, ConfigDict, Field


class PublicationFacts(BaseModel):
    model_config = ConfigDict(frozen=True)
    publication_type: str | None = None
    publishing_format: str | None = None
    issue_designation: str | None = None
    edition_types: tuple[str, ...] = ()
    distribution: tuple[str, ...] = ()
    binding: str | None = None
    construction: str | None = None
    volume_designation: str | None = None
    volume_number: int | None = None


class PublicationRead(PublicationFacts):
    sources: dict[str, str] = Field(default_factory=dict)
    inherited: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()
