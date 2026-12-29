"""Read-only release grouping. A listing, a library issue and a file are distinct."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.publication import binding_options, publication_label

if TYPE_CHECKING:
    from collections.abc import Mapping


_LOCG_EDITION_URL = re.compile(
    r"https://leagueofcomicgeeks\.com/comic/([1-9][0-9]*)/[a-z0-9]+(?:-[a-z0-9]+)*"
    r"(?:\?variant=([1-9][0-9]*))?"
)


def release_base_id(url: object, release_id: object) -> str | None:
    """Validate both parts of an edition link. A variant ID is not an issue ID."""
    if not isinstance(url, str) or len(url) > 2048:
        return None
    match = _LOCG_EDITION_URL.fullmatch(url)
    if match is None:
        return None
    base, variant = match.groups()
    return base if base != variant and (variant or base) == positive_id(release_id) else None


def positive_id(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        return ExternalIdentityRef(
            IdentityNamespace.LOCG, MetadataEntityKind.SERIES, str(value)
        ).external_id
    except ValueError:
        return None


_ORDINALS = {
    word: str(index)
    for index, word in enumerate(
        ["second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth"],
        start=2,
    )
}
_PRINTING = re.compile(
    rf"\b(?:([2-9]|[1-9][0-9]+)(?:st|nd|rd|th)|({'|'.join(_ORDINALS)}))"
    r"\s+print(?:ing)?\b|\breprint\b",
    re.I,
)


@dataclass(frozen=True)
class ReleaseEdition:
    base: str
    binding: str | None
    printing: str | None

    @property
    def binding_label(self) -> str | None:
        return publication_label(self.binding) if self.binding else None


def edition_of(release: Mapping[str, object]) -> ReleaseEdition | None:
    """Only validated edition URLs can join covers or distinguish printings."""
    base = release_base_id(release.get("locg_url"), release.get("locg_issue_id"))
    if not base:
        return None
    display = str(release.get("display_title") or "")
    title = str(release.get("title") or display)
    bindings = binding_options(title) if not release.get("issue_number") else set()
    binding = next(iter(bindings)) if len(bindings) == 1 else None
    match = _PRINTING.search(title) or _PRINTING.search(display)
    printing = None
    if match:
        printing = match[1] or _ORDINALS.get((match[2] or "").lower(), "reprint")
    return ReleaseEdition(base, binding, printing)


def primary_id(source: Mapping[str, object]) -> str | None:
    base = release_base_id(source.get("locg_url"), source.get("locg_issue_id"))
    if base != positive_id(source.get("locg_issue_id")) or any(
        source.get(key)
        for key in ("is_variant", "variant_of", "variant_parent_issue_id", "variant_id")
    ):
        return None
    return base


def series_release(source: Mapping[str, object]) -> bool:
    """A separate book, reprint or variant cannot authorize the parent run."""
    edition = edition_of(source)
    return bool(
        edition
        and not edition.printing
        and not edition.binding
        and primary_id(source)
        and str(source.get("issue_number") or "").strip()
    )
