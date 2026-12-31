"""A label belongs to the issue. A choice is an opaque reference to verified evidence."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from pullbox.schemas.metadata_issue_universes import IssueUniverseEntry

type Key = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class SubjectChoice(IssueUniverseEntry):
    profile: Key | None


class SubjectAssignments(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    revision: Key
    choices: tuple[SubjectChoice, ...] = Field(min_length=1, max_length=128)


class SubjectMember(SubjectChoice):
    native: bool
    identity_label: str


class SubjectOption(BaseModel):
    key: Key
    name: str
    designation: str | None
    label: str


class SubjectOptions(BaseModel):
    revision: Key
    profiles: tuple[SubjectOption, ...]
    members: tuple[SubjectMember, ...]


class SavedSubject(BaseModel, frozen=True):
    kind: str
    name: str
    designation: str | None
    profile_id: int | None
    stale: bool

    @property
    def label(self) -> str:
        return f"{self.name} ({self.designation})" if self.designation else self.name
