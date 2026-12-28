"""Read the shared naming tokens as hints, never as embedded provider evidence."""

from __future__ import annotations

import re
from dataclasses import dataclass

from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.naming_fields import NAMING_PROVIDERS, NAMING_TYPE_DISPLAY_NAMES

_PREFIX = {prefix: IdentityNamespace(ns) for ns, _, prefix in NAMING_PROVIDERS}
_TAG = re.compile(r"\[(" + "|".join(_PREFIX) + r")-([1-9][0-9]{0,17})\]", re.I | re.ASCII)
# Bare digits are ambiguous outside the old Pullbox series folder layout.
_LABELS = "|".join(re.escape(label) for label in set(NAMING_TYPE_DISPLAY_NAMES.values()) if label)
_FOLDER = re.compile(
    r"^(?P<name>.+?)\s+\((?P<year>[0-9]{4}|Unknown Year)\)"
    rf"(?:\s+\[(?:{_LABELS})\])*"
    r"(?:\s+(?:\[(?P<bracket>[1-9][0-9]{0,9})\]|(?P<bare>[1-9][0-9]{3,9})))?$",
    re.IGNORECASE,
)
_BOOK_SUBTITLE = re.compile(
    r"(\((?:[0-9]{4}|Unknown Year)\)\s+(?:TPB|Trade Paperback|HC|Hardcover|Omnibus(?: HC| TPB)?|"
    r"Compendium|Vol\.?|Volume|GN|OGN|Deluxe)(?:\s+[0-9]+)?)\s+-\s+(?:Book|Volume|Vol\.?)\s+[0-9]+$",
    re.IGNORECASE,
)


def without_tags(text: str) -> str:
    return _TAG.sub(" ", text).strip() if "[" in text else text


def comic_stem(stem: str) -> str:
    """A generated book subtitle isn't a second volume/issue number."""
    return _BOOK_SUBTITLE.sub(r"\1", without_tags(stem))


def _ids(text: str, kind: MetadataEntityKind) -> tuple[ExternalIdentityRef, ...]:
    return tuple(
        dict.fromkeys(
            ExternalIdentityRef(_PREFIX[prefix.lower()], kind, number)
            for prefix, number in _TAG.findall(text)
        )
    )


@dataclass(frozen=True)
class NamingIds:
    series: tuple[ExternalIdentityRef, ...]
    # Filenames can also repeat SeriesIds. A known series tag is not an issue claim.
    file: tuple[ExternalIdentityRef, ...]

    def diagnostics(self) -> dict[str, list[list[str]]]:
        return {
            key: [[ref.namespace.value, ref.external_id] for ref in refs]
            for key, refs in (("series", self.series), ("file", self.file))
            if refs
        }


def naming_ids(folder: str, filename: str = "") -> NamingIds:
    series = _ids(folder, MetadataEntityKind.SERIES)
    match = _FOLDER.fullmatch(without_tags(folder))
    if match and (number := match["bracket"] or match["bare"]) and int(number) <= 2147483647:
        legacy = ExternalIdentityRef(IdentityNamespace.COMICVINE, MetadataEntityKind.SERIES, number)
        if legacy not in series:
            series += (legacy,)
    return NamingIds(series, _ids(filename, MetadataEntityKind.ISSUE))


def folder_identity(folder: str) -> tuple[str, int | None, int | None] | None:
    match = _FOLDER.fullmatch(without_tags(folder))
    if not match:
        return None
    ids = naming_ids(folder).series
    if not ids:
        return None
    cv = next(
        (int(ref.external_id) for ref in ids if ref.namespace == IdentityNamespace.COMICVINE), None
    )
    if len({ref.namespace for ref in ids}) != len(ids) or (cv and cv > 2147483647):
        cv = None
    year = match["year"]
    return " ".join(match["name"].split()), int(year) if year.isdigit() else None, cv
