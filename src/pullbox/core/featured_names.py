"""Bounded cast suggestions. Appearance alone does not establish a leading role."""

from collections.abc import Iterable
from itertools import islice
from typing import Literal

from pullbox.core.comicinfo_text import descriptive_text, selectable_single_line

type CastKind = Literal["character", "team", "appearance"]
type FeaturedNames = tuple[tuple[CastKind, str], ...]
MAX_NAMES = 128
APPEARANCE_FIELDS = ("characters", "teams", "locations")
APPEARANCE_GROUP = (*APPEARANCE_FIELDS, "universes")
type ResourceIds = tuple[str | None, ...]


def resource_id(value: object) -> str | None:
    if type(value) not in (str, int):
        return None
    key = str(value)
    return (
        key if 1 <= len(key) <= 32 and key.isascii() and key.isdecimal() and key[0] != "0" else None
    )


def cast_names(
    characters: Iterable[object], teams: Iterable[object], appearances: Iterable[object] = ()
) -> FeaturedNames:
    found: dict[str, tuple[CastKind, str]] = {}
    groups: tuple[tuple[CastKind, Iterable[object]], ...] = (
        ("character", characters),
        ("team", teams),
        ("appearance", appearances),
    )
    for kind, values in groups:
        for raw in islice(values, MAX_NAMES * 2):
            if not isinstance(raw, str) or len(raw) > 255:
                continue
            value = raw.strip()
            if not selectable_single_line(value) or value in {"?", "-"}:
                continue
            try:
                descriptive_text(value)
            except ValueError:
                continue
            found.setdefault(value.casefold(), (kind, value))
            if len(found) == MAX_NAMES:
                return tuple(found.values())
    return tuple(found.values())


def resource_names(rows: object) -> list[str]:
    if not isinstance(rows, list):
        return []
    return [
        name
        for row in rows[:MAX_NAMES]
        if isinstance(row, dict) and isinstance(name := row.get("name"), str) and len(name) <= 255
    ]


def list_choices(
    characters: object, teams: object, locations: object
) -> tuple[dict[str, tuple[str, ...]], dict[str, ResourceIds]]:
    """A partial list is useful for lead suggestions, not for replacing a whole field."""
    choices: dict[str, tuple[str, ...]] = {}
    identifiers: dict[str, ResourceIds] = {}
    for key, rows in (("characters", characters), ("teams", teams), ("locations", locations)):
        if not isinstance(rows, list) or not 0 < len(rows) <= MAX_NAMES:
            continue
        names = tuple(name for _, name in cast_names(resource_names(rows), ()))
        if len(names) == len(rows) and (
            key != "characters" or all("," not in name for name in names)
        ):
            choices[key] = names
            ids = tuple(resource_id(row.get("id")) for row in rows)
            known = [value for value in ids if value]
            if known and len(known) == len(set(known)):
                identifiers[key] = ids
    return choices, identifiers
