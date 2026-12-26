"""Explain a completed search decision without changing eligibility or ranking."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pullbox.core.search_preferences import PUBLICATION_LABELS
from pullbox.core.type_semantics import TypeFamily, issue_type_family
from pullbox.models.issue import IssueType
from pullbox.services.search_runtime import should_auto_grab

if TYPE_CHECKING:
    from pullbox.services.release_validator import ValidationResult
    from pullbox.services.search_targets import IssueSearchTarget


def _label(kind: IssueType) -> str:
    return PUBLICATION_LABELS[kind.value].lower()


def _year_note(t: IssueSearchTarget, v: ValidationResult) -> str | None:
    if (
        v.year_match_basis == "explicit_series_year_mismatch"
        and v.parsed.volume_year
        and t.series_year
    ):
        return (
            f"The release lists the {v.parsed.volume_year} series run. "
            f"Check it against the {t.series_year} run in your library."
        )
    if v.year_match is False:
        years = t.matching_year_context.publication_years or (t.discovery_year,)
        expected = " or ".join(str(year) for year in years if year)
        if expected and v.parsed.year:
            return f"Release year: {v.parsed.year}. Library year: {expected}. Check the edition."
        return "The release year differs from the library. Check the series run."
    if v.year_match_basis == "series_window":
        return "The year fits the series run, but the issue's publication year is unverified."
    if v.year_match is None and not v.identifier_match:
        # A set can span several years without a date for the individual book.
        if v.parsed.is_pack and v.review_reason:
            return None
        if v.parsed.year:
            return "The library has no confirmed year for comparison. Check the series run."
        return "The release has no confirmed year. Check the series run."
    return None


def _type_note(t: IssueSearchTarget, v: ValidationResult, kind: IssueType) -> str:
    if kind == IssueType.ONE_SHOT:
        return "The release does not confirm the requested one-shot. Check the designation."
    if kind in {IssueType.HC, IssueType.TPB}:
        return f"The release does not confirm the requested {_label(kind)} binding."
    if kind == IssueType.VOLUME and v.parsed.issue_type != IssueType.ISSUE:
        return f"Release type: {_label(v.parsed.issue_type)}. Verify the requested volume."
    if kind == IssueType.GN and t.publication.binding:
        binding = t.publication.binding.replace("_", " ")
        return f"Check that the release is the requested graphic novel with {binding} binding."
    return f"Check whether the release is the requested {_label(kind)}."


def review_notes(
    target: IssueSearchTarget,
    validation: ValidationResult,
    thresholds: dict[str, str],
    *,
    generic: bool = False,
) -> tuple[str, ...]:
    """Supplement the blocking reason and size warning only when queuing a review."""
    v = validation
    kind = v.matching_type or target.issue_type
    notes: list[str] = []
    if generic and not v.review_reason:
        notes.append("Generic search result. Check the issue and edition.")
    if year := _year_note(target, v):
        notes.append(year)
    if v.publisher_mismatch:
        notes.append("The publisher differs from the library. Check the imprint and edition.")
    if not v.review_reason:
        if v.type_penalty:
            notes.append(_type_note(target, v, kind))
        if v.issue_check_skipped:
            if issue_type_family(kind) == TypeFamily.COLLECTION:
                notes.append("Volume number unconfirmed. Check which book the release contains.")
            else:
                notes.append("Issue number unconfirmed. Check the file contents.")
        if v.match_type not in {"exact", "alternate", "none"}:
            notes.append("The series titles differ. Compare the full title and series run.")

    for policy in dict.fromkeys((kind, target.issue_type)):
        threshold = thresholds.get(policy.value, "high")
        label = PUBLICATION_LABELS[policy.value]
        if threshold == "never":
            notes.append(f"Automatic downloads are disabled for {label} in Search settings.")
            break
        if not (notes or v.review_reason or v.size_warning) and not should_auto_grab(
            v.confidence, policy, thresholds
        ):
            notes.append(
                f"Match confidence is {v.confidence.value}. Search settings require "
                f"{threshold} confidence for {label}."
            )
    return tuple(notes)
