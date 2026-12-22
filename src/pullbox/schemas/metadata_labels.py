"""Bounded issue label lists and their format-specific separators."""

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from pullbox.core.metroninfo import MAX_METRONINFO_FIELD_LENGTH


def _distinct_lines(values: tuple[str, ...]) -> tuple[str, ...]:
    if any(not v.isprintable() or v != v.strip() for v in values) or len(
        {v.casefold() for v in values}
    ) != len(values):
        raise ValueError("Use distinct printable labels, one per line")
    return values


def _labels(values: tuple[str, ...]) -> tuple[str, ...]:
    if any("," in v for v in values):
        raise ValueError("Use distinct printable labels without commas")
    return _distinct_lines(values)


type IssueTextList = Annotated[
    tuple[Annotated[str, Field(min_length=1, max_length=255)], ...],
    Field(min_length=1, max_length=128),
    AfterValidator(_distinct_lines),
]


MAX_ISSUE_CHARACTERS = 512
type CharacterList = Annotated[
    tuple[Annotated[str, Field(min_length=1, max_length=255)], ...],
    Field(min_length=1, max_length=MAX_ISSUE_CHARACTERS),
    AfterValidator(_distinct_lines),
]


type IssueLabels = Annotated[
    tuple[Annotated[str, Field(min_length=1, max_length=255)], ...],
    Field(min_length=1, max_length=128),
    AfterValidator(_labels),
]
_LABELS: TypeAdapter[tuple[str, ...]] = TypeAdapter(IssueLabels)


class GenreProjection(BaseModel):
    """File-only evidence. Never materialize a default as an issue label."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    source: Literal["series", "stories", "issue", "clear"]
    names: IssueLabels | None
    previous: IssueLabels | None = None


_CHARACTERS: TypeAdapter[tuple[str, ...]] = TypeAdapter(CharacterList)
type MetronTitleList = Annotated[
    tuple[Annotated[str, Field(min_length=1, max_length=MAX_METRONINFO_FIELD_LENGTH)], ...],
    Field(min_length=1, max_length=128),
    AfterValidator(_distinct_lines),
]
_METRON_TITLES: TypeAdapter[tuple[str, ...]] = TypeAdapter(MetronTitleList)
METRON_TITLE_LISTS = {"reprints": "Reprints/Reprint", "story_titles": "Stories/Story"}

# ComicInfo stores a single CSV element; MetronInfo stores individual resources.
LABEL_XML_PATHS = {
    "genres": ("Genre", "Genres/Genre"),
    "tags": ("Tags", "Tags/Tag"),
    "characters": ("Characters", "Characters/Character"),
    "teams": ("Teams", "Teams/Team"),
    "locations": ("Locations", "Locations/Location"),
}


def selectable_labels(
    value: object, *, metron_titles: bool = False, characters: bool = False
) -> bool:
    if value is None:
        return True
    try:
        adapter = _METRON_TITLES if metron_titles else _CHARACTERS if characters else _LABELS
        adapter.validate_python(value)
    except ValidationError:
        return False
    return True
