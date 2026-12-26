"""Keep a small, display-only snapshot of the evidence behind a queued match."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from pullbox.core.issue_numbers import format_issue_number
from pullbox.core.publication import legacy_publication, publication_label
from pullbox.core.type_semantics import TypeFamily, issue_type_family
from pullbox.models.issue import IssueType
from pullbox.services.search_matching import (
    binding_agrees,
    expected_binding,
    matching_type,
    offered_editions,
    release_attributes,
    release_identifiers,
)

if TYPE_CHECKING:
    from pullbox.providers.direct.contract import DirectCandidate
    from pullbox.services.release_validator import ValidationResult
    from pullbox.services.search_targets import IssueSearchTarget

Comparison = dict[str, dict[str, str]]
_PARTIAL_UPC = re.compile(r"\bUPC[: ]+([0-9]{12})(?![0-9]|[ +\-][0-9]{5})", re.I)


def _row(expected: str, detected: str, note: str = "") -> dict[str, str]:
    row = {"expected": expected, "detected": detected}
    if note:
        row["note"] = note
    return row


def _labels(values: set[str]) -> str:
    return ", ".join(publication_label(value) for value in sorted(values))


def _issue_row(
    target: IssueSearchTarget, result: ValidationResult, direct: DirectCandidate | None
) -> dict[str, str]:
    parsed = result.parsed
    expected = "#" + target.effective_issue_number_text
    numbers = direct.parsed.issue_numbers if direct else []
    if parsed.pack_range:
        return _row(expected, "#" + parsed.pack_range, "Check coverage")
    if len(numbers) > 1:
        return _row(expected, ", ".join("#" + n.lstrip("#") for n in numbers), "Check coverage")
    number = parsed.issue_number_text
    if not number and parsed.issue_number is not None:
        number = format_issue_number(parsed.issue_number)
    if not number and numbers:
        number = numbers[0].lstrip("#")
    note = "Alternative number" if result.number_basis == "alternative" else ""
    if parsed.is_pack or (number and result.issue_check_skipped):
        note = "Check coverage"
    return _row(expected, "#" + number if number else "", note)


def _identifier_rows(target: IssueSearchTarget, titles: set[str]) -> Comparison:
    rows: Comparison = {}
    for scheme, wanted, raw, code in release_identifiers(target, titles):
        key = scheme.lower()
        note = ""
        if not code:
            note = "Unverified"
        elif code != wanted:
            note = "Different"
        elif raw != wanted:
            note = "Equivalent"
        if key in rows and rows[key]["detected"] != raw:
            note = "Check codes"
            raw = rows[key]["detected"] + ", " + raw
        rows[key] = _row(wanted, raw, note)
    # A shared product prefix is useful to see but never confirms a particular cover.
    if target.upc and "upc" not in rows:
        partial = {raw for title in titles for raw in _PARTIAL_UPC.findall(title)}
        if partial:
            rows["upc"] = _row(target.upc, ", ".join(sorted(partial)), "Partial")
    return rows


def review_comparison(
    target: IssueSearchTarget, result: ValidationResult, direct: DirectCandidate | None = None
) -> Comparison:
    """Use the original release, not a synthetic member used to validate a pack."""
    parsed = result.parsed
    kind = result.matching_type or matching_type(target)
    publication = target.publication
    titles = {result.release.title}
    if direct:
        titles.add(direct.raw_title)
    facts, bindings, publishers = release_attributes(titles, direct)
    series = parsed.series_name or (direct.parsed.series_title if direct else "")
    note = "Alias" if result.match_type == "alternate" else ""
    if series and result.match_type not in {"exact", "alternate", "none"}:
        note = "Check title"
    rows = {"series": _row(target.series_title, series, note)}
    collection = issue_type_family(kind) is TypeFamily.COLLECTION
    if collection:
        # A library slot (often #1) isn't the number printed on the book.
        volume = target.discovery_volume or ""
        found = parsed.volume or (direct.parsed.volume if direct else None)
        if not found:
            found = next((str(f.volume_number) for f in facts if f.volume_number), None)
        if not found and issue_type_family(parsed.issue_type) is TypeFamily.COLLECTION:
            found = parsed.issue_number_text
            if not found and parsed.issue_number is not None:
                found = format_issue_number(parsed.issue_number)
        if found and found.lower().startswith("v") and found[1:].isdigit():
            found = str(int(found[1:]))
        rows["volume"] = _row(volume, found or "", "Check coverage" if parsed.is_pack else "")
    else:
        rows["issue"] = _issue_row(target, result, direct)

    years = target.matching_year_context.publication_years
    run = target.discovery_series_year
    if parsed.volume_year or (years and run and run not in years):
        note = "Different" if result.year_match_basis == "explicit_series_year_mismatch" else ""
        rows["run"] = _row(str(run or ""), str(parsed.volume_year or ""), note)
    expected_year = " or ".join(map(str, years)) or str(target.discovery_year or "")
    detected_year = parsed.year or (direct.parsed.year if direct else None)
    year_note = ""
    if result.year_match is False and result.year_match_basis != "explicit_series_year_mismatch":
        year_note = "Different"
    elif result.year_match_basis == "series_window":
        year_note = "Run only"
    if parsed.pack_years:
        rows["year"] = _row(expected_year, "-".join(map(str, parsed.pack_years)), "Check coverage")
    elif detected_year or years or not parsed.volume_year:
        rows["year"] = _row(expected_year, str(detected_year or ""), year_note)

    # Do not present e.g. Hardcover as both a publication type and a binding.
    fallback = legacy_publication(kind.value)
    expected_type = publication.publication_type
    if publication.sources.get("publication_type") == "legacy" and kind != target.issue_type:
        expected_type = None
    if (
        "publication_type" not in publication.sources
        or publication.sources["publication_type"] == "legacy"
    ):
        expected_type = expected_type or fallback.publication_type
    types = {f.publication_type for f in facts if f.publication_type}
    detected_type = legacy_publication(parsed.issue_type.value).publication_type
    if (
        not types
        and detected_type
        and (parsed.issue_type != IssueType.ISSUE or parsed.issue_number is not None)
    ):
        types.add(detected_type)
    if expected_type or types:
        rows["type"] = _row(
            publication_label(expected_type) if expected_type else "", _labels(types)
        )
    designations = {IssueType.ANNUAL, IssueType.SPECIAL}
    designation = kind.value if kind in designations else publication.issue_designation
    detected_designations = {f.issue_designation for f in facts if f.issue_designation}
    if parsed.issue_type in designations:
        detected_designations.add(parsed.issue_type.value)
    if designation or detected_designations:
        rows["designation"] = _row(
            publication_label(designation) if designation else "", _labels(detected_designations)
        )
    if IssueType.ONE_SHOT in (kind, parsed.issue_type):
        rows["format"] = _row(
            "One-shot" if kind == IssueType.ONE_SHOT else "",
            "One-shot" if parsed.issue_type == IssueType.ONE_SHOT else "",
        )
    binding = expected_binding(target, kind)
    if binding or bindings:
        different = binding and any(not binding_agrees(binding, b) for b in bindings)
        rows["binding"] = _row(
            publication_label(binding) if binding else "",
            _labels(bindings),
            "Different" if different else "",
        )
    editions = set(publication.edition_types)
    if publication.sources.get("edition_types") == "legacy" and kind != target.issue_type:
        editions.clear()
    editions.update(fallback.edition_types)
    offered = offered_editions(facts, titles)
    if editions or offered:
        rows["edition"] = _row(_labels(editions), _labels(offered))
    if publishers:
        rows["publisher"] = _row(
            target.publisher or "",
            ", ".join(sorted(publishers)),
            "Different" if result.publisher_mismatch else "",
        )
    if result.release_language:
        rows["language"] = _row(target.language or "", result.release_language)
    rows.update(_identifier_rows(target, titles))
    return rows
