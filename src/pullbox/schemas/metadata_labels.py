"""Bounded issue label lists and their format-specific separators."""

from typing import Annotated, Literal
from unicodedata import normalize

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from pullbox.core.featured_names import APPEARANCE_GROUP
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


_KEYWORDS: TypeAdapter[tuple[str, ...]] = TypeAdapter(IssueTextList)


def normalize_keywords(value: object) -> tuple[str, ...]:
    """Normalize library choices without rewriting raw provider labels or personal tags."""
    if isinstance(value, str):
        value = value.replace("\r\n", "\n").split("\n")
    if not isinstance(value, (tuple, list)):
        raise ValueError("Expected one keyword per line")
    names = []
    for label in value:
        if not isinstance(label, str) or not label.replace("\u00a0", " ").isprintable():
            raise ValueError("Expected printable keywords")
        name = " ".join(normalize("NFC", label).split())
        # Don't title-case acronyms, proper names, or punctuation inside a label.
        names.append(name[:1].upper() + name[1:] if name.islower() else name)
    return _KEYWORDS.validate_python(names)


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
# Lists that require last-write proof before refresh may replace nonempty XML.
MANAGED_LIST_FIELDS = (*APPEARANCE_GROUP, "story_titles")

# ComicInfo stores a single CSV element; MetronInfo stores individual resources.
LABEL_XML_PATHS = {
    "genres": ("Genre", "Genres/Genre"),
    "tags": ("Tags", "Tags/Tag"),
    "characters": ("Characters", "Characters/Character"),
    "teams": ("Teams", "Teams/Team"),
    "locations": ("Locations", "Locations/Location"),
}


def selectable_labels(
    value: object,
    *,
    metron_titles: bool = False,
    characters: bool = False,
    places_or_teams: bool = False,
) -> bool:
    if value is None:
        return True
    try:
        adapter = _METRON_TITLES if metron_titles else _CHARACTERS if characters else _LABELS
        if places_or_teams:
            adapter = _KEYWORDS
        adapter.validate_python(value)
    except ValidationError:
        return False
    return True
