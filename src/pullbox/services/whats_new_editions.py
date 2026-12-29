"""Read-only release grouping. A listing, a library issue and a file are distinct."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pullbox.core.publication import binding_options, publication_label
from pullbox.services.whats_new_actions import positive_id, release_base_id

if TYPE_CHECKING:
    from collections.abc import Mapping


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
