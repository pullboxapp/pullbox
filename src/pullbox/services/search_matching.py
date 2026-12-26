"""Compare saved publication facts with release evidence, without changing file matching."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pullbox.core.import_publication import publication_hint
from pullbox.core.issue_barcodes import barcode_gtin, exact_cover_code
from pullbox.core.issue_numbers import format_issue_number, normalize_issue_number_text
from pullbox.core.languages import language_code
from pullbox.core.name_matcher import NameMatcher
from pullbox.core.publication import binding_options
from pullbox.core.publisher_names import BUILTINS, key
from pullbox.core.release_year_matching import ReleaseYearContext, match_release_year
from pullbox.core.type_semantics import TypeFamily, issue_type_family
from pullbox.models.issue import IssueType
from pullbox.services.search_query_helpers import without_repeated_event

if TYPE_CHECKING:
    from pullbox.core.release_parser import ParsedRelease
    from pullbox.core.source_metadata import SourceMetadata
    from pullbox.providers.direct.contract import DirectCandidate
    from pullbox.services.search_targets import IssueSearchTarget

_EDITIONS = {"original_graphic_novel", "omnibus", "compendium"}
_GENERIC_PAPER = {"paperback", "softcover"}
_PAPER = _GENERIC_PAPER | {"trade_paperback", "mass_market_paperback"}
_ISBN = re.compile(r"\bISBN(?:-1[03])?[: ]+([0-9](?:[ -]?[0-9]){8,11}[ -]?[0-9X])\b", re.I)
_UPC = re.compile(r"\bUPC[: ]+([0-9]{12}[ +\-]?[0-9]{5})\b", re.I)
_LABEL = re.compile(r"[\[(]([^\[\]()]{1,100})[\])]")


def matching_type(t: IssueSearchTarget) -> IssueType:
    """Resolve the semantic family before applying legacy compatibility rules."""
    p = t.publication

    def current(field: str) -> bool:
        return field not in p.conflicts and p.sources.get(field) != "legacy"

    if current("issue_designation"):
        if p.issue_designation in {"annual", "special"}:
            return IssueType(p.issue_designation)
        if p.issue_designation == "regular":
            return IssueType.ISSUE
    # A one-shot publishing schedule can describe a bound graphic novel.
    # Resolve its edition independently of that schedule.
    if current("edition_types") and p.edition_types:
        for label, kind in (
            ("omnibus", IssueType.OMNIBUS),
            ("compendium", IssueType.COMPENDIUM),
            ("original_graphic_novel", IssueType.OGN),
            ("deluxe", IssueType.DELUXE),
        ):
            if label in p.edition_types:
                return kind
    if current("publication_type") and p.publication_type == "graphic_novel":
        return IssueType.GN
    if current("binding"):
        if p.binding == "hardcover":
            return IssueType.HC
        if p.binding == "trade_paperback":
            return IssueType.TPB
    if current("publication_type") and p.publication_type == "collected_edition":
        if issue_type_family(t.issue_type) != TypeFamily.COLLECTION:
            return IssueType.VOLUME
    elif current("publishing_format") and p.publishing_format == "one_shot":
        return IssueType.ONE_SHOT
    elif (
        current("publication_type")
        and p.publication_type == "single_issue"
        and issue_type_family(t.issue_type) == TypeFamily.COLLECTION
    ):
        return IssueType.ISSUE
    # A saved blank blocks a legacy default in the same dimension.
    if (
        t.issue_type in {IssueType.ANNUAL, IssueType.SPECIAL}
        and "issue_designation" in p.sources
        and not p.issue_designation
    ):
        return IssueType.ISSUE
    if (
        t.issue_type == IssueType.ONE_SHOT
        and "publishing_format" in p.sources
        and current("publishing_format")
    ):
        return IssueType.ISSUE
    if (
        t.issue_type in {IssueType.HC, IssueType.TPB}
        and "binding" in p.sources
        and current("binding")
    ):
        return IssueType.VOLUME
    if (
        t.issue_type in {IssueType.OMNIBUS, IssueType.COMPENDIUM, IssueType.DELUXE, IssueType.OGN}
        and "edition_types" in p.sources
        and current("edition_types")
    ):
        return IssueType.VOLUME
    return t.issue_type


@dataclass
class ReleaseEvidence:
    rejection: str | None = None
    review: str | None = None
    identifier: str | None = None
    publisher_mismatch: bool = False
    language: str | None = None
    alternative: bool = False
    book_number: int | None = None
    compatible_binding: bool = False


def fractional_pack_endpoint(t: IssueSearchTarget, parsed: ParsedRelease) -> bool:
    """An explicitly named endpoint may be reviewed, never inferred from a range."""
    if (
        parsed.issue_type != IssueType.ISSUE
        or not parsed.series_name
        or not parsed.pack_range
        or not parsed.pack_years
        or parsed.volume_year not in (None, t.series_year)
        or not re.fullmatch(r"[0-9]+\.[0-9]+", t.effective_issue_number_text)
        or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?-[0-9]+(?:\.[0-9]+)?", parsed.pack_range)
    ):
        return False
    first, last = parsed.pack_range.split("-")
    start, end = parsed.pack_years
    return (
        t.effective_issue_number_text in {first, last}
        and float(first) < float(last)
        and any(start <= year <= end for year in t.matching_year_context.publication_years)
        and NameMatcher.normalize(parsed.series_name)
        in {NameMatcher.normalize(name) for name in (t.series_title, *t.search_aliases)}
    )


def _alternative_matches(t: IssueSearchTarget, m: SourceMetadata) -> bool:
    """Alternative numbers require exact corroboration, never fuzzy or tolerance matches."""
    if not (t.verified_alternative and t.alternative_number and m.issue_number_text and m.year):
        return False
    if m.issue_number_text == t.effective_issue_number_text or not m.series_name:
        return False
    years = t.matching_year_context.publication_years
    return (
        (m.year in years if years else m.year == t.discovery_series_year)
        and normalize_issue_number_text(t.alternative_number) == m.issue_number_text
        and NameMatcher.normalize(m.series_name)
        in {NameMatcher.normalize(name) for name in (t.series_title, *t.search_aliases)}
        and not (
            m.parsed_release
            and m.parsed_release.volume_year
            and m.parsed_release.volume_year != t.discovery_series_year
        )
    )


def _dotted_series(m: SourceMetadata) -> str | None:
    """A dotted release can leave scanner credits attached to the parsed series."""
    if not m.issue_number_text or not m.issue_number_text.isdecimal() or not m.year:
        return None
    suffix = re.search(
        rf"\.0*{m.issue_number_text}(?:\.of\.\d+)?(?:\.([a-z]+))?\.{m.year}\.(?:webrip|digital)\b",
        m.original_title,
        re.I,
    )
    if not suffix or (suffix[1] and key(suffix[1]) not in BUILTINS):
        return None
    return m.original_title[: suffix.start()].replace(".", " ").strip()


def identity_review_reason(
    m: SourceMetadata,
    series: str,
    kind: IssueType,
    issue_title: str | None,
    match_method: str,
    title_match: str,
    identifier: str | None,
) -> str | None:
    """Similarity can find a candidate but cannot establish a distinct series identity."""
    if kind == IssueType.ISSUE and match_method == "implicit_issue_one":
        return "No issue number in the release. Verify that this is issue #1."
    if kind == IssueType.ISSUE and m.volume and not m.year and not identifier:
        return "The release specifies a volume but no year. Verify the series run."
    if title_match in {"exact", "alternate"}:
        return None

    expected = NameMatcher.normalize(series)
    actual = NameMatcher.normalize(m.series_name or "")
    if title_match == "token_set":
        # Moving an article is harmless; changing word order or multiplicity is not.
        articles = {"the", "a", "an"}
        if [w for w in actual.split() if w not in articles] == [
            w for w in expected.split() if w not in articles
        ]:
            return None
    if m.issue_type == kind and kind in {IssueType.SPECIAL, IssueType.ANNUAL}:
        labels = {kind.value}
        if kind == IssueType.SPECIAL:
            labels.add("special edition")
        if m.year:
            labels.update({f"{m.year} {kind.value}", f"{kind.value} {m.year}"})
        if any(expected == f"{actual} {label}" for label in labels):
            return None
    if m.issue_number is not None:
        if issue_title and actual == NameMatcher.normalize(f"{series} {issue_title}"):
            return None
        dotted = _dotted_series(m)
        if dotted and NameMatcher.normalize(dotted) == expected:
            return None
    return "The series title is only a partial or similar match. Verify the full series title."


def explicit_special_series(m: SourceMetadata, series: str) -> str | None:
    """Compare the title without a suffix already confirmed by the release parser."""
    if m.issue_type != IssueType.SPECIAL or not m.series_name or not m.issue_number_text:
        return None
    expected = NameMatcher.normalize(series)
    actual = NameMatcher.normalize(m.series_name)
    if expected not in {f"{actual} special", f"{actual} special edition"}:
        return None
    # The parser also removes internal type words. Do not move one into a suffix.
    if f" {expected} " not in f" {NameMatcher.normalize(m.original_title)} ":
        return None
    return m.series_name


def special_review_series(
    m: SourceMetadata,
    series: str,
    number: str | float,
    year: int | None,
    context: ReleaseYearContext | None,
) -> str | None:
    """Only an exact, explicitly numbered and dated single can stand in for a missing label."""
    if (
        m.issue_type != IssueType.ISSUE
        or not m.issue_number_text
        or m.issue_number_text != normalize_issue_number_text(number)
        or m.year is None
        or not m.series_name
        or m.volume
    ):
        return None
    date = match_release_year(
        m.year,
        wanted_year=year,
        context=context,
        volume_year=m.parsed_release.volume_year if m.parsed_release else None,
        tolerance=0,
    )
    if not date.matches or date.weak:
        return None

    base = without_repeated_event(series.strip())
    base = re.sub(r"\s+special(?: edition)?$", "", base, flags=re.I).rstrip(" :-")
    name = _dotted_series(m) or m.series_name
    return name if base and NameMatcher.normalize(name) == NameMatcher.normalize(base) else None


def _binding_agrees(wanted: str, actual: str) -> bool:
    return wanted == actual or (
        wanted in _PAPER
        and actual in _PAPER
        and (wanted in _GENERIC_PAPER or actual in _GENERIC_PAPER)
    )


def compare_release(
    t: IssueSearchTarget, m: SourceMetadata, kind: IssueType, direct: DirectCandidate | None
) -> ReleaseEvidence:
    p = t.publication
    e = ReleaseEvidence()
    titles = {m.original_title}
    publishers = {m.publisher} if m.publisher else set()
    if direct:
        titles.add(direct.raw_title)
        e.language = language_code(direct.parsed.language)
        if direct.parsed.publisher:
            publishers.add(direct.parsed.publisher)
    for title in titles:
        for label in _LABEL.findall(title):
            publisher = re.sub(r"\s+[12][0-9]{3}$", "", label.strip())
            if key(publisher) in BUILTINS:
                publishers.add(publisher)
    if t.publisher:
        e.publisher_mismatch = any(not t.publisher_names.same(t.publisher, v) for v in publishers)

    conflicts = set(p.conflicts) & {
        "binding",
        "edition_types",
        "publication_type",
        "publishing_format",
        "volume_number",
        "issue_designation",
        "volume_designation",
    }
    if conflicts:
        e.review = (
            "Disputed publication details: "
            + ", ".join(sorted(k.replace("_", " ") for k in conflicts))
            + "."
        )
    facts = [publication_hint(title).facts for title in titles]
    bindings = set().union(*(binding_options(title) for title in titles))
    if direct:
        for label in (direct.parsed.edition, direct.parsed.format):
            if label:
                facts.append(publication_hint(label, label=True).facts)
                bindings.update(binding_options(label))
    # A verified edition can refine an HC/TPB target without erasing its binding.
    binding = p.binding
    if p.sources.get("binding") == "legacy" and kind not in {IssueType.HC, IssueType.TPB}:
        binding = None
    if p.edition_types and p.sources.get("binding") in {None, "legacy"} and not binding:
        binding = {IssueType.HC: "hardcover", IssueType.TPB: "trade_paperback"}.get(t.issue_type)
    if binding and bindings:
        e.compatible_binding = all(_binding_agrees(binding, b) for b in bindings)
        if not e.compatible_binding:
            found = ", ".join(sorted(b.replace("_", " ") for b in bindings))
            e.review = f"Binding differs: expected {binding.replace('_', ' ')}, found {found}."
    expected = _EDITIONS.intersection(p.edition_types)
    if p.sources.get("edition_types") == "legacy" and kind != t.issue_type:
        expected.clear()
    offered = {v for f in facts for v in f.edition_types if v in _EDITIONS}
    if len(expected) > 1:
        e.review = "The library has conflicting edition labels."
    elif expected and offered and expected != offered:
        e.rejection = "Edition mismatch: the release describes a different collection."

    if issue_type_family(kind) is TypeFamily.COLLECTION:
        volumes: set[float] = {f.volume_number for f in facts if f.volume_number}
        if direct and direct.parsed.volume and re.fullmatch(r"[0-9]{1,4}", direct.parsed.volume):
            volumes.add(int(direct.parsed.volume))
        if p.volume_number and "volume_number" not in p.conflicts:
            if (
                issue_type_family(m.issue_type) is TypeFamily.COLLECTION
                and m.issue_number is not None
            ):
                volumes.add(m.issue_number)
            if volumes and volumes != {p.volume_number}:
                e.rejection = f"Volume mismatch: expected book {p.volume_number}."
            elif volumes and t.effective_issue_number_text == format_issue_number(t.issue_number):
                e.book_number = p.volume_number
    elif kind == IssueType.ISSUE:
        e.alternative = _alternative_matches(t, m)
        if e.alternative and direct and direct.parsed.year and direct.parsed.year != m.year:
            e.alternative = False

    for scheme, pattern, wanted in (("ISBN", _ISBN, t.isbn), ("UPC", _UPC, t.upc)):
        if not wanted:
            continue
        for title in titles:
            for raw in pattern.findall(title):
                code = exact_cover_code(raw) if scheme == "UPC" else barcode_gtin("isbn", raw)
                if code and code != wanted:
                    e.review = f"The release {scheme} differs from the library edition."
                elif code:
                    e.identifier = scheme
    return e
