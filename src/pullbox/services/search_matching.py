"""Compare saved publication facts with release evidence, without changing file matching."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pullbox.core.import_publication import publication_hint
from pullbox.core.issue_barcodes import barcode_gtin, exact_cover_code
from pullbox.core.issue_numbers import format_issue_number, normalize_issue_number_text
from pullbox.core.issue_title import (
    VOLUME_RANGE_RE,
    collection_title_number,
    collection_title_subtitle,
)
from pullbox.core.languages import language_code
from pullbox.core.name_matcher import NameMatcher
from pullbox.core.publication import binding_options, normalize
from pullbox.core.publisher_names import BUILTINS, key
from pullbox.core.release_year_matching import ReleaseYearContext, match_release_year
from pullbox.core.type_semantics import TypeFamily, issue_type_family
from pullbox.models.issue import IssueType
from pullbox.services.search_query_helpers import without_repeated_event

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pullbox.core.release_parser import ParsedRelease
    from pullbox.core.source_metadata import SourceMetadata
    from pullbox.providers.direct.contract import DirectCandidate
    from pullbox.schemas.publication import PublicationFacts
    from pullbox.services.search_targets import IssueSearchTarget

_EDITIONS = {"original_graphic_novel", "omnibus", "compendium"}
_EDITION_TYPES = {
    IssueType.OMNIBUS: "omnibus",
    IssueType.COMPENDIUM: "compendium",
    IssueType.OGN: "original_graphic_novel",
    IssueType.DELUXE: "deluxe",
}
_BINDINGS = {IssueType.HC: "hardcover", IssueType.TPB: "trade_paperback"}
_EDITION_LABEL = re.compile(r"\b[\w'\u2019]+[ ._-]+edition\b", re.I)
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
        for kind, label in _EDITION_TYPES.items():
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
    corroborated_type: bool = False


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


def binding_agrees(wanted: str, actual: str) -> bool:
    return wanted == actual or (
        wanted in _PAPER
        and actual in _PAPER
        and (wanted in _GENERIC_PAPER or actual in _GENERIC_PAPER)
    )


def offered_editions(facts: list[PublicationFacts], titles: set[str]) -> set[str]:
    offered = {label for f in facts for label in f.edition_types}
    for title in titles:
        for label in _EDITION_LABEL.findall(title):
            offered.update(normalize(label=label.replace(".", " ")).edition_types)
    return offered


def _collection_review(
    t: IssueSearchTarget,
    kind: IssueType,
    release_kind: IssueType,
    facts: list[PublicationFacts],
    titles: set[str],
    bindings: set[str],
    e: ReleaseEvidence,
) -> str | None:
    """A binding describes the physical copy, not the contents of an edition."""
    p = t.publication
    expected = set(p.edition_types)
    if p.sources.get("edition_types") == "legacy" and kind != t.issue_type:
        expected.clear()
    if (e.compatible_binding or kind == release_kind) and kind in _EDITION_TYPES:
        expected.add(_EDITION_TYPES[kind])
    offered = offered_editions(facts, titles)
    expected_family = expected & _EDITIONS
    offered_family = offered & _EDITIONS
    if len(expected_family) > 1:
        return "The library has conflicting edition labels."
    if expected_family and offered_family and expected_family != offered_family:
        e.rejection = "Edition mismatch: the release describes a different collection."
        return None
    if missing := expected - offered:
        labels = ", ".join(sorted(v.replace("_", " ") for v in missing))
        return f"Edition not confirmed: the release does not specify {labels}."
    # A legacy type alone is not an exhaustive list of editions. The semantic
    # matcher already discounts unlike labels when no publication facts exist.
    if (extra := offered - expected) and (
        expected or p.publication_type or p.binding or release_kind not in _EDITION_TYPES
    ):
        labels = ", ".join(sorted(v.replace("_", " ") for v in extra))
        return f"Verify the release edition: {labels}."
    if any(f.issue_designation in {"annual", "special"} for f in facts):
        return "Verify the release designation against the collected book."
    publications = {f.publication_type for f in facts if f.publication_type}
    if p.sources.get("publication_type") != "legacy" and p.publication_type in {
        "collected_edition",
        "graphic_novel",
    }:
        if publications - {p.publication_type}:
            return "Publication type differs: verify the graphic novel or collected edition."
    elif "graphic_novel" in publications and kind not in {IssueType.GN, IssueType.OGN}:
        return "Verify the graphic novel against the requested collection."
    if len(bindings) > 1 and not bindings <= _GENERIC_PAPER:
        return "The release specifies multiple bindings. Verify the edition."
    return None


def _corroborated_book(
    t: IssueSearchTarget, m: SourceMetadata, kind: IssueType, volumes: set[float]
) -> bool:
    """Confirm a generic book label with a saved ordinal or an exact, distinctive subtitle."""
    p = t.publication
    if (
        kind not in {IssueType.GN, IssueType.VOLUME}
        or m.issue_type not in {IssueType.VOLUME, IssueType.HC, IssueType.TPB}
        or not volumes
        or p.volume_designation == "part"
        or collection_title_number(t.issue_title) not in (None, m.issue_number_text)
        or (p.volume_number is None and "volume_number" in p.sources)
    ):
        return False
    hint = m.diagnostics.get("volume_subtitle_hint")
    if isinstance(hint, dict):
        expected = collection_title_subtitle(t.issue_title)
        raw = str(hint.get("subtitle") or "").lstrip(" :-\u2012\u2013\u2014")
        subtitle = NameMatcher.normalize(raw)
        return bool(expected and subtitle and NameMatcher.normalize(expected) == subtitle)
    return (
        p.publication_type in {"collected_edition", "graphic_novel"}
        and p.sources.get("publication_type") != "legacy"
        and p.volume_number is not None
        and p.sources.get("volume_number") != "legacy"
        and volumes == {p.volume_number}
    )


def _exact_numbered_release(
    t: IssueSearchTarget, m: SourceMetadata, direct: DirectCandidate | None, number: str
) -> bool:
    """Only relax a type-label penalty, never a title, number, date or set ambiguity."""
    if (
        not m.year
        or not m.series_name
        or t.multiple_series_runs
        or m.issue_number_text != number
        or not number.isdecimal()
        or NameMatcher.normalize(m.series_name) != NameMatcher.normalize(t.series_title)
        or (m.parsed_release and m.parsed_release.is_pack)
        or VOLUME_RANGE_RE.search(m.original_title)
    ):
        return False
    if direct and (
        direct.parsed.year not in (None, m.year)
        or VOLUME_RANGE_RE.search(direct.raw_title)
        or (direct.parsed.volume and direct.parsed.volume.lstrip("0") != number)
        or any(n.lstrip("0") != number for n in direct.parsed.issue_numbers)
    ):
        return False
    years = t.matching_year_context.publication_years
    return m.year in years if years else m.year == t.discovery_series_year


def release_attributes(
    titles: set[str], direct: DirectCandidate | None
) -> tuple[list[PublicationFacts], set[str], set[str]]:
    """Use the same title and provider labels for matching and Intervention."""
    facts = [publication_hint(title).facts for title in titles]
    bindings = set().union(*(binding_options(title) for title in titles))
    publishers: set[str] = set()
    if direct:
        for label in (direct.parsed.edition, direct.parsed.format):
            if label:
                facts.append(publication_hint(label, label=True).facts)
                bindings.update(binding_options(label))
        if direct.parsed.publisher:
            publishers.add(direct.parsed.publisher)
    for title in titles:
        for label in _LABEL.findall(title):
            publisher = re.sub(r"\s+[12][0-9]{3}$", "", label.strip())
            if key(publisher) in BUILTINS:
                publishers.add(publisher)
    return facts, bindings, publishers


def expected_binding(t: IssueSearchTarget, kind: IssueType) -> str | None:
    # A verified edition can refine an HC/TPB target without erasing its binding.
    p = t.publication
    binding = p.binding
    if p.sources.get("binding") == "legacy" and kind not in {IssueType.HC, IssueType.TPB}:
        binding = None
    if p.sources.get("binding") in {None, "legacy"} and not binding:
        binding = _BINDINGS.get(kind) or (_BINDINGS.get(t.issue_type) if p.edition_types else None)
    return binding


def release_identifiers(
    target: IssueSearchTarget, titles: set[str]
) -> Iterator[tuple[str, str, str, str | None]]:
    """Yield the requested code, printed label and validated comparison value together."""
    for scheme, pattern, wanted in (("ISBN", _ISBN, target.isbn), ("UPC", _UPC, target.upc)):
        if not wanted:
            continue
        for title in titles:
            for raw in pattern.findall(title):
                code = exact_cover_code(raw) if scheme == "UPC" else barcode_gtin("isbn", raw)
                yield scheme, wanted, raw, code


def compare_release(
    t: IssueSearchTarget, m: SourceMetadata, kind: IssueType, direct: DirectCandidate | None
) -> ReleaseEvidence:
    p = t.publication
    e = ReleaseEvidence()
    titles = {m.original_title}
    if direct:
        titles.add(direct.raw_title)
        e.language = language_code(direct.parsed.language)
    facts, bindings, publishers = release_attributes(titles, direct)
    if m.publisher:
        publishers.add(m.publisher)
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
    binding = expected_binding(t, kind)
    if binding and bindings:
        e.compatible_binding = all(binding_agrees(binding, b) for b in bindings)
        if not e.compatible_binding:
            found = ", ".join(sorted(b.replace("_", " ") for b in bindings))
            e.review = f"Binding differs: expected {binding.replace('_', ' ')}, found {found}."
    if issue_type_family(kind) is TypeFamily.COLLECTION:
        review = _collection_review(t, kind, m.issue_type, facts, titles, bindings, e)
        e.review = e.review or review
        volumes: set[float] = {f.volume_number for f in facts if f.volume_number}
        if m.volume and (match := re.fullmatch(r"v0*(\d{1,3})", m.volume, re.I)):
            volumes.add(int(match[1]))
        if direct and direct.parsed.volume and re.fullmatch(r"[0-9]{1,4}", direct.parsed.volume):
            volumes.add(int(direct.parsed.volume))
        if volumes and p.volume_designation == "part":
            e.review = e.review or "Verify the part number. The release specifies a book or volume."
        if len(volumes) > 1:
            e.review = e.review or "The release lists conflicting volumes."
        if p.volume_number and "volume_number" not in p.conflicts:
            if (
                issue_type_family(m.issue_type) is TypeFamily.COLLECTION
                and m.issue_number is not None
            ):
                volumes.add(m.issue_number)
            if not volumes:
                e.review = e.review or f"The release does not confirm volume {p.volume_number}."
            elif volumes != {p.volume_number}:
                e.rejection = f"Volume mismatch: expected book {p.volume_number}."
            elif t.effective_issue_number_text == format_issue_number(t.issue_number):
                e.book_number = p.volume_number
        number = str(e.book_number) if e.book_number else t.effective_issue_number_text
        if (
            not e.review
            and not e.rejection
            and (not binding or binding in bindings)
            and _corroborated_book(t, m, kind, volumes)
            and _exact_numbered_release(t, m, direct, number)
        ):
            e.corroborated_type = True
    elif kind == IssueType.ONE_SHOT and m.issue_type == IssueType.ISSUE:
        e.corroborated_type = (
            p.publication_type == "single_issue"
            and p.publishing_format == "one_shot"
            and all(
                p.sources.get(field) not in {None, "legacy"}
                for field in ("publication_type", "publishing_format")
            )
            and t.series_issue_count == 1
            and t.effective_issue_number_text == "1"
            and not (binding or bindings or p.edition_types or m.volume)
            and not any(f.edition_types or f.issue_designation or f.volume_number for f in facts)
            and _exact_numbered_release(t, m, direct, "1")
        )
    elif kind == IssueType.ISSUE:
        e.alternative = _alternative_matches(t, m)
        if e.alternative and direct and direct.parsed.year and direct.parsed.year != m.year:
            e.alternative = False

    for scheme, wanted, _, code in release_identifiers(t, titles):
        if code and code != wanted:
            e.review = f"The release {scheme} differs from the library edition."
        elif code:
            e.identifier = scheme
    return e
