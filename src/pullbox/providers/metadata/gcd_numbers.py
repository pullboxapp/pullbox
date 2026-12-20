"""Separate GCD numbering annotations without changing library issue syntax."""

import re

from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.schemas.metadata_sources import EditionChoices, ProviderIssueRead

_DESIGNATION = re.compile(
    r"(?P<primary>[^\[\]()]+?)"
    r"(?: *\((?P<alternate>[0-9]{1,12})\))?"
    r"(?: *\[(?P<label>[^\[\]]{1,120})\])?"
)
_NOT_COVER = re.compile(
    r"\b(?:printing|reprint|edition|ashcan|réédition|hrn|nn|error|numbered)\b", re.I
)


def cover_label(number: object) -> str | None:
    """A bracketed cover can name only the artist. Years and printing notes aren't covers."""
    if not isinstance(number, str) or len(number) > 320 or not number.isprintable():
        return None
    match = _DESIGNATION.fullmatch(number.strip())
    if not match or not match["label"]:
        return None
    label = match["label"].strip()
    if not any(c.isalpha() for c in label) or _NOT_COVER.search(label):
        return None
    return label


def normalize_gcd_issue(
    row: ProviderIssueRead, *, detail: bool = False, variant: bool | None = False
) -> ProviderIssueRead:
    raw = row.issue_number_text
    if len(raw) > 320 or not raw.isprintable():
        return row
    match = _DESIGNATION.fullmatch(raw.strip())
    if not match:
        return row
    label = cover_label(raw) if match["label"] else None
    if match["label"] and not label:
        return row
    primary = match["primary"].strip()
    try:
        key = normalize_issue_number_text(primary)
    except ValueError:
        return row
    if match["alternate"] or label:
        if variant is None:
            raise ValueError("Cached GCD designation lacks variant evidence")
        row.gcd_number = raw
        if variant:
            return row
        row.alternative_number_choice = match["alternate"]
        # Never turn a separately listed cover into another base issue on add or refresh.
        # Only an exact detail lookup (reviewed or already linked ID) can use its number.
        if not label or detail:
            row.issue_number_text = primary
        if detail and label and not (row.edition_choices and row.edition_choices.label):
            if row.edition_choices:
                row.edition_choices = row.edition_choices.model_copy(update={"label": label})
            else:
                row.edition_choices = EditionChoices(label=label)
    row.issue_number_key = key
    return row
