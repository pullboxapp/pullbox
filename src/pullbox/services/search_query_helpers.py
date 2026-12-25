"""Search query construction, category filtering, and result dedupe helpers."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from pullbox.core.issue_numbers import format_issue_number
from pullbox.core.issue_title import collection_title_fragment, collection_title_subtitle
from pullbox.core.publication import publication_label
from pullbox.core.type_semantics import TypeFamily, issue_type_family
from pullbox.models.issue import IssueType
from pullbox.providers.base import SearchQuery

if TYPE_CHECKING:
    from collections.abc import Callable

    from pullbox.providers.base import ReleaseResult
    from pullbox.services.search_targets import IssueSearchTarget
    from pullbox.services.search_types import IssueSearchMode

# Default Newznab/Torznab categories for comic searches.
# 7020 = EBook, 7030 = Comics. The parent 7000 is intentionally excluded.
DEFAULT_COMIC_CATEGORIES = ["7020", "7030"]

# Allowlist: standard Newznab 4-digit category IDs for Books.
_ALLOWED_CATEGORY_IDS = frozenset({"7020", "7030"})
_ALLOWED_CATEGORY_NAMES = frozenset({"book", "comic", "ebook", "e-book", "magazine"})

# Collection types where release titles typically omit issue numbers.
_COLLECTION_TYPES = frozenset(
    {
        IssueType.TPB,
        IssueType.OMNIBUS,
        IssueType.HC,
        IssueType.COMPENDIUM,
        IssueType.VOLUME,
        IssueType.GN,
        IssueType.OGN,
        IssueType.DELUXE,
        IssueType.ONE_SHOT,
    }
)

# Per-type search query keywords. Types not listed use plain series+issue query.
_TYPE_QUERY_KEYWORDS: dict[str, list[str]] = {
    "annual": ["Annual"],
    "tpb": ["TPB", "Vol"],
    "hc": ["HC", "Hardcover"],
    "omnibus": ["Omnibus"],
    "gn": ["GN", "Graphic Novel"],
    "ogn": ["OGN", "Original Graphic Novel"],
    "deluxe": ["Deluxe Edition", "Deluxe"],
    "compendium": ["Compendium"],
    "volume": ["Vol", "Volume"],
}


def _is_better_release(
    new: ReleaseResult,
    existing: ReleaseResult,
    size_rank: Callable[[int | None], int] | None = None,
) -> bool:
    """Return True if *new* should replace *existing* when titles match."""
    new_seeders = (new.seeders or 0) if new.is_torrent else 0
    existing_seeders = (existing.seeders or 0) if existing.is_torrent else 0
    if new_seeders != existing_seeders:
        return new_seeders > existing_seeders
    if size_rank and new.size_bytes != existing.size_bytes:
        new_rank = size_rank(new.size_bytes)
        existing_rank = size_rank(existing.size_bytes)
        if new_rank != existing_rank:
            return new_rank > existing_rank
    return (new.grabs or 0) > (existing.grabs or 0)


def _append_unique(values: list[str], value: str) -> None:
    if value and value not in values:
        values.append(value)


def _extract_subtitle(issue_title: str) -> str | None:
    """Compatibility helper for callers that require a multi-word subtitle."""
    cleaned = re.sub(
        r"^(?:Vol(?:ume)?\.?\s*\d+|Part\s+\d+|Book\s+\d+|#?\d+)\s*[:\-\u2013\u2014]\s*",
        "",
        issue_title.strip(),
        flags=re.IGNORECASE,
    )
    if not cleaned or cleaned == issue_title.strip():
        if ":" in issue_title:
            cleaned = issue_title.split(":", 1)[1].strip()
        elif " - " in issue_title:
            cleaned = issue_title.split(" - ", 1)[1].strip()
        else:
            return None
    if cleaned and len(cleaned.split()) >= 2:
        return cleaned
    return None


def _collection_query_strings(target: IssueSearchTarget) -> list[str]:
    """Build bounded title-first queries for a collection target."""
    queries: list[str] = []
    title_fragment = collection_title_fragment(target.issue_title)
    if title_fragment:
        _append_unique(queries, _sanitize_query(f"{target.series_title} {title_fragment}"))
    for query in _build_type_queries(
        target.series_title,
        target.issue_number,
        target.issue_type,
        issue_number_text=target.discovery_volume or target.effective_issue_number_text,
    ):
        _append_unique(queries, query)
    return queries


def _is_comic_category(category: str | None) -> bool:
    """Check if a result's category is compatible with comics."""
    if not category:
        return True

    parts = [p.strip() for p in category.split(",") if p.strip()]
    if not parts:
        return True

    has_standard_category = False

    for part in parts:
        if part.isdigit() and len(part) == 4:
            has_standard_category = True
            if part in _ALLOWED_CATEGORY_IDS:
                return True
            continue

        if part.isdigit() and len(part) > 4:
            continue

        lower = part.lower()
        has_standard_category = True
        if any(kw in lower for kw in _ALLOWED_CATEGORY_NAMES):
            return True

    return not has_standard_category


def _sanitize_query(query: str) -> str:
    """Remove special characters that break indexer searches."""
    cleaned = re.sub(r"[;:!?]", " ", query)
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def query_key(query: SearchQuery) -> str:
    """Compare rendered terms, including numbers supplied separately by Fast."""
    text = query.series_title
    if query.issue_number is not None:
        text += f" {format_issue_number(query.issue_number)}"
    return _sanitize_query(text).casefold()


def _dated_title(title: str) -> bool:
    # Only explicit publication dates, not numbers in names such as 2000 AD.
    year = r"(?:19|20)\d{2}"
    return bool(
        re.search(
            rf"\b{year}\s+(?:annual|special|edition)\b|"
            rf"\b(?:annual|special|edition|free comic book day|fcbd)\s+{year}\b|"
            rf"\({year}\)",
            title,
            re.IGNORECASE,
        )
    )


def _standard_issue_query_variants(
    series_title: str,
    issue_number: float | None,
    *,
    issue_number_text: str | None = None,
) -> list[str]:
    """Build issue query variants for indexers with strict issue-number token matching."""
    if issue_number is None:
        return [_sanitize_query(series_title)]
    numeric_text = format_issue_number(issue_number)
    if issue_number_text is not None and issue_number_text != numeric_text:
        return [_sanitize_query(f"{series_title} {issue_number_text}")]
    if issue_number != int(issue_number):
        return [_sanitize_query(f"{series_title} {issue_number_text or numeric_text}")]

    issue_int = int(issue_number)
    variants = [
        str(issue_int),
        f"{issue_int:02d}",
        f"#{issue_int:02d}",
        f"{issue_int:03d}",
        f"#{issue_int:03d}",
    ]
    queries: list[str] = []
    for variant in variants:
        query = _sanitize_query(f"{series_title} {variant}")
        if query not in queries:
            queries.append(query)
    return queries


def _build_type_queries(
    series_title: str,
    issue_number: float | None,
    issue_type: IssueType,
    *,
    issue_number_text: str | None = None,
) -> list[str]:
    """Build search query strings, appending type keywords for non-standard types."""
    keywords = _TYPE_QUERY_KEYWORDS.get(issue_type.value, [])

    if not keywords:
        return _standard_issue_query_variants(
            series_title,
            issue_number,
            issue_number_text=issue_number_text,
        )

    queries: list[str] = []
    number = issue_number_text or (
        format_issue_number(issue_number) if issue_number is not None else ""
    )
    for kw in keywords:
        _append_unique(queries, _sanitize_query(_qualified(series_title, kw, number)))
    return queries


def _legacy_queries(
    target: IssueSearchTarget,
    *,
    mode: IssueSearchMode,
    force_generic: bool = False,
) -> list[SearchQuery]:
    """Build search queries for one issue target and mode."""
    issue_type = target.issue_type
    if mode == "fast":
        exact_differs_from_numeric = target.effective_issue_number_text != format_issue_number(
            target.issue_number
        )
        if exact_differs_from_numeric or (issue_type == IssueType.ISSUE and not force_generic):
            return [
                SearchQuery(
                    series_title=query_string,
                    issue_number=None,
                    year=target.discovery_year,
                    issue_type=issue_type.value,
                )
                for query_string in _standard_issue_query_variants(
                    target.series_title,
                    target.issue_number,
                    issue_number_text=target.effective_issue_number_text,
                )
            ]
        if issue_type_family(issue_type) is TypeFamily.COLLECTION and not force_generic:
            return [
                SearchQuery(
                    series_title=query_string,
                    issue_number=None,
                    year=target.discovery_year,
                    issue_type=issue_type.value,
                )
                for query_string in _collection_query_strings(target)
            ]
        return [
            SearchQuery(
                series_title=target.series_title,
                issue_number=target.issue_number,
                year=target.discovery_year,
                issue_type=issue_type.value,
            )
        ]

    if force_generic:
        query_strings = _build_type_queries(
            target.series_title,
            target.issue_number,
            IssueType.ISSUE,
            issue_number_text=target.effective_issue_number_text,
        )
    else:
        query_strings = _collection_query_strings(target)
        if issue_type_family(issue_type) is not TypeFamily.COLLECTION:
            query_strings = _build_type_queries(
                target.series_title,
                target.issue_number,
                issue_type,
                issue_number_text=target.effective_issue_number_text,
            )

    if not force_generic and issue_type in _COLLECTION_TYPES:
        plain = _sanitize_query(target.series_title)
        if plain not in query_strings:
            query_strings.append(plain)

    if not force_generic and not _dated_title(target.series_title):
        for year in target.discovery_years:
            _append_unique(query_strings, _sanitize_query(f"{target.series_title} {year}"))

    if not force_generic and issue_type in _COLLECTION_TYPES and target.issue_title:
        subtitle = collection_title_subtitle(target.issue_title)
        if subtitle:
            subtitle_query = _sanitize_query(f"{target.series_title} {subtitle}")
            if subtitle_query not in query_strings:
                query_strings.append(subtitle_query)

    return [
        SearchQuery(
            series_title=query_string,
            issue_number=None,
            year=target.discovery_year,
            issue_type=issue_type.value,
        )
        for query_string in query_strings
    ]


def _qualified(title: str, keyword: str, number: str) -> str:
    if re.search(rf"\b{re.escape(keyword)}\b", title, re.IGNORECASE):
        return f"{title} {number}"
    return f"{title} {keyword} {number}"


def _publication_terms(target: IssueSearchTarget) -> list[str]:
    """Use distinct hints, not the Cartesian product of formats and names."""
    p = target.publication
    title = target.series_title
    number = target.effective_issue_number_text
    volume = target.discovery_volume
    terms = []
    if target.discovery_type in {IssueType.ANNUAL, IssueType.SPECIAL, IssueType.ONE_SHOT}:
        terms.append(
            _qualified(title, target.discovery_type.value.replace("_", " ").title(), number)
        )
    if volume and target.issue_title:
        fragment = collection_title_fragment(target.issue_title)
        if fragment:
            terms.append(f"{title} {fragment}")
    if (
        p.volume_number
        and volume
        and not {"volume_designation", "volume_number"}.intersection(p.conflicts)
    ):
        label = {"book": "Book", "part": "Part"}.get(p.volume_designation or "", "Vol")
        terms.append(_qualified(title, label, volume))
    if p.binding and "binding" not in p.conflicts:
        binding = {"hardcover": "HC", "trade_paperback": "TPB", "softcover": "SC"}.get(
            p.binding, publication_label(p.binding)
        )
        terms.append(_qualified(title, binding, volume or number))
    for edition in p.edition_types:
        if edition != "standard":
            terms.append(_qualified(title, publication_label(edition), volume or number))
    if target.discovery_type == IssueType.GN:
        terms.append(_qualified(title, "GN", volume or number))
    if target.series_issue_count == 1 and (volume or target.discovery_type == IssueType.ONE_SHOT):
        year = target.discovery_year
        terms.append(f"{title} {year}" if year and not _dated_title(title) else title)
    return terms


def without_repeated_event(title: str) -> str:
    # Only trim a repeated event name, e.g. "Batman: ... Batman Day Special Edition".
    # "Judgment Day Special Edition" must not turn into "Judgment".
    event = re.fullmatch(r"([\w-]+)\b(.+?)\s+\1 Day Special Edition", title, re.IGNORECASE)
    return (event[1] + event[2]).rstrip(" :-\u2013\u2014") if event else title


def _deep_discovery_terms(target: IssueSearchTarget) -> list[str]:
    """Only change the search wording; leave the validator's identity intact."""
    title = target.series_title.strip()
    shorter = re.sub(r"^(?:the|an?)\s+", "", title, flags=re.IGNORECASE)
    if target.discovery_type == IssueType.SPECIAL:
        shorter = without_repeated_event(shorter)

    terms: list[str] = []
    number = target.effective_issue_number_text
    volume = target.discovery_volume
    if shorter and shorter != title:
        if issue_type_family(target.discovery_type) == TypeFamily.COLLECTION:
            terms.append(shorter)
        else:
            if target.discovery_type == IssueType.ANNUAL:
                shorter = _qualified(shorter, "Annual", "").strip()
            terms.append(f"{shorter} {number}")
            if re.fullmatch(r"[0-9]{1,2}", number):
                terms.append(f"{shorter} {number.zfill(3)}")

    # A standalone hardcover's placeholder #1 isn't evidence of a volume.
    numbered = (
        target.issue_type == IssueType.VOLUME
        or target.publication.volume_number
        or (target.discovery_type == IssueType.TPB and target.series_issue_count != 1)
        or (target.series_issue_count or 0) > 1
    )
    if (
        numbered
        and volume
        and re.fullmatch(r"[0-9]+", volume)
        and re.fullmatch(r"[0-9]+", number)
        and not {"volume_number", "volume_designation"}.intersection(target.publication.conflicts)
    ):
        stem = shorter or title
        padded = volume.zfill(2)
        terms.extend([f"{stem} v{padded}", f"{stem} Vol {padded}"])
    return terms


def build_issue_queries(
    target: IssueSearchTarget,
    *,
    mode: IssueSearchMode,
    force_generic: bool = False,
) -> list[SearchQuery]:
    """Preserve exact searches and bound discovery to six fast or twelve deep terms."""
    original = _legacy_queries(target, mode=mode, force_generic=force_generic)
    if force_generic:
        return original
    result: list[SearchQuery] = []
    seen: set[str] = set()
    limit = 6 if mode == "fast" else 12

    def add(query: SearchQuery) -> None:
        key = query_key(query)
        if key and key not in seen and len(result) < limit:
            result.append(query)
            seen.add(key)

    def hint(term: str) -> None:
        add(
            SearchQuery(
                series_title=_sanitize_query(term),
                year=target.discovery_year,
                issue_type=target.discovery_type.value,
            )
        )

    for query in original:
        add(query)
    for term in _publication_terms(target):
        hint(term)
    if mode == "deep":
        number = target.effective_issue_number_text
        if target.uses_number_hints:
            if year := target.discovery_release_year:
                hint(f"{target.series_title} {year}")
                hint(f"{target.series_title} {number} {year}")
            for label in target.verified_search_terms[:2]:
                hint(f"{target.series_title} {label}")
            fractions = {
                "0.5": ("1/2", "\u00bd"),
                "0.25": ("1/4", "\u00bc"),
                "0.75": ("3/4", "\u00be"),
            }
            for spelling in fractions.get(number, ()):
                hint(f"{target.series_title} {spelling}")
            if number.startswith("-") and number[1:].isdigit():
                hint(f"{target.series_title} -{number[1:].zfill(3)}")
        alternative = (target.alternative_number or "").removeprefix("#")
        if re.fullmatch(r"[+-]?[0-9]{1,12}(?:\.[0-9]+)?(?:-?[A-Za-z]+)?", alternative):
            hint(f"{target.series_title} {alternative}")
        for alias in target.search_aliases[:2]:
            hint(f"{alias} {number}")
        for term in _deep_discovery_terms(target):
            hint(term)
    return result


def build_auto_fallback_queries(target: IssueSearchTarget) -> list[SearchQuery]:
    """Build fallback queries matching the existing manual-search behavior."""
    if target.issue_type != IssueType.ISSUE:
        fallback_issue: float | None = target.issue_number
        if target.issue_type in _COLLECTION_TYPES:
            fallback_issue = None
        generic_queries = _build_type_queries(
            target.series_title,
            fallback_issue,
            IssueType.ISSUE,
            issue_number_text=(
                target.effective_issue_number_text if fallback_issue is not None else None
            ),
        )
        return [
            SearchQuery(
                series_title=query_string,
                issue_number=None,
                year=target.discovery_year,
                issue_type=target.issue_type.value,
            )
            for query_string in generic_queries
        ]

    if target.effective_issue_number_text != format_issue_number(target.issue_number):
        return [
            SearchQuery(
                series_title=_sanitize_query(
                    f"{target.series_title} {target.effective_issue_number_text}"
                ),
                issue_number=None,
                year=target.discovery_year,
                issue_type=target.issue_type.value,
            )
        ]

    return [
        SearchQuery(
            series_title=_sanitize_query(target.series_title),
            issue_number=None,
            year=target.discovery_year,
            issue_type=target.issue_type.value,
        )
    ]


def _dedupe_release_results(
    results: list[ReleaseResult], *, size_rank: Callable[[int | None], int] | None = None
) -> list[ReleaseResult]:
    """Deduplicate releases by URL and normalized title, keeping the better copy."""

    deduped: list[ReleaseResult] = []
    seen_urls: set[str] = set()
    title_index: dict[str, int] = {}

    for result in results:
        if result.download_url in seen_urls:
            continue
        title_key = result.title.lower().strip()
        if title_key in title_index:
            idx = title_index[title_key]
            if _is_better_release(result, deduped[idx], size_rank):
                seen_urls.discard(deduped[idx].download_url)
                seen_urls.add(result.download_url)
                deduped[idx] = result
            continue

        title_index[title_key] = len(deduped)
        seen_urls.add(result.download_url)
        deduped.append(result)

    return deduped
