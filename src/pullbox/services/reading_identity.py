"""Display-only comic identity shared by reading shelves and the embedded reader."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pullbox.core.issue_title import collection_title_number
from pullbox.core.publication import publication_label

if TYPE_CHECKING:
    from pullbox.schemas.publication import PublicationRead


@dataclass(frozen=True, slots=True)
class ReadingIdentity:
    title: str
    subtitle: str
    book: bool


_FORMAT_TITLE = re.compile(
    r"(?:hc|tpb|sc|gn|ogn|hardcover|softcover|trade paperback|(?:original )?graphic novel"
    r"|omnibus|compendium|hc\s*/\s*tpb|tpb\s*/\s*hc)",
    re.IGNORECASE,
)
_WRITTEN_VOLUME = re.compile(
    r"^(?:vol(?:ume)?\.?|book|part)\s+(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\b",
    re.IGNORECASE,
)


def reading_identity(
    series: str,
    year: int | None,
    number: str,
    title: str | None,
    issue_count: int,
    publication: PublicationRead,
) -> ReadingIdentity:
    """Keep the precise library number for navigation, even for a standalone book."""
    name = (title or "").strip()
    if name.casefold() == series.casefold() or _FORMAT_TITLE.fullmatch(name):
        name = ""
    date = str(year) if year else ""
    editions = [publication_label(e) for e in publication.edition_types if e != "standard"]
    kind = publication.publication_type
    book_evidence = (
        publication.binding
        or publication.volume_number
        or {"omnibus", "compendium", "original_graphic_novel"}.intersection(
            publication.edition_types
        )
    )
    book = kind in {"graphic_novel", "collected_edition"} or (
        (kind is None or publication.sources.get("publication_type") == "legacy")
        and bool(book_evidence)
    )
    if not book:
        label = f"{series} #{number}"
        if not name or name.casefold() == label.casefold():
            return ReadingIdentity(label, date, False)
        run = f"{series} ({date})" if date else series
        return ReadingIdentity(name, f"{run} #{number}", False)

    parts = []
    if not (collection_title_number(name) or _WRITTEN_VOLUME.match(name)):
        if publication.volume_number is not None:
            designation = publication_label(publication.volume_designation or "volume")
            parts.append(f"{designation} {publication.volume_number}")
        elif issue_count > 1 or number != "1":
            parts.append(f"#{number}")
    if name:
        parts.append(name)
    if editions:
        parts.extend(editions)
    elif kind == "graphic_novel":
        parts.append(publication_label(kind))
    if publication.binding:
        parts.append(publication_label(publication.binding))
    if not parts and kind:
        parts.append(publication_label(kind))
    if date:
        parts.append(date)
    return ReadingIdentity(series, " · ".join(dict.fromkeys(parts)), True)
