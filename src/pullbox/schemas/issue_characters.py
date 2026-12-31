"""Names are accepted metadata. Only locally verified profiles can be linked."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class CharacterAssignments(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    profiles: dict[
        Annotated[str, Field(min_length=1, max_length=255)],
        Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)] | Literal["auto"] | None,
    ] = Field(max_length=512)


class CharacterOption(BaseModel):
    id: int
    group: int
    name: str
    label: str
    aliases: tuple[str, ...]
    roles: tuple[str, ...]


class CharacterOptions(BaseModel):
    revision: str
    profiles: tuple[CharacterOption, ...]
    assigned: dict[str, int | None]
    automatic: dict[str, int]
    identified: tuple[str, ...]
    stale: tuple[str, ...]
