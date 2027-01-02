"""Pure release grouping, filtering and sorting shared by What's New and API v2."""

from __future__ import annotations

from datetime import date
from functools import cmp_to_key
from math import isfinite
from typing import TYPE_CHECKING, Any

from pullbox.services.whats_new_actions import (
    WhatsNewSelectionError,
    release_series_id,
    selectable_release_id,
)
from pullbox.services.whats_new_editions import edition_of, primary_id, release_base_id
from pullbox.services.whats_new_issue_state import ambiguous_primary_ids

if TYPE_CHECKING:
    from collections.abc import Iterable

RELEASE_SORTS = {
    "release",
    "-release",
    "date",
    "-date",
    "issue",
    "-issue",
    "publisher",
    "-publisher",
    "pulls",
    "-pulls",
    "rating",
    "-rating",
    "price",
    "-price",
    "variants",
    "-variants",
}


def payload_view(payload: dict[str, Any]) -> dict[str, Any]:
    view = dict(payload)
    store_date = None
    if "store_date" in view:
        view["store_date"] = parse_date(view["store_date"])
        store_date = view["store_date"] if isinstance(view["store_date"], date) else None
    if "issues" in view and isinstance(view["issues"], list):
        releases = _current_week_release_values(view["issues"], store_date)
        raw_count = len(releases)
        view["issues"] = release_list_view(releases)
        view["count"] = len(view["issues"])
        view["variant_rows_hidden"] = raw_count - len(view["issues"])
    if "weeks" in view and isinstance(view["weeks"], list):
        view["weeks"] = [week_view(week) for week in view["weeks"]]
        week_values = [week for week in view["weeks"] if isinstance(week, dict)]
        view["issues"] = upcoming_release_list_view(week_values)
        view["count"] = len(view["issues"])
        view["variant_rows_hidden"] = sum(
            parse_int(week.get("variant_rows_hidden")) or 0 for week in week_values
        )
    return view


def filter_releases(
    releases: Iterable[dict[str, Any]],
    *,
    q: str,
    publisher: str,
) -> list[dict[str, Any]]:
    normalized_query = _normalize_text(q)
    normalized_publisher = _normalize_text(publisher)
    filtered: list[dict[str, Any]] = []
    for release in releases:
        if normalized_publisher and _release_publisher_name(release) != normalized_publisher:
            continue
        if normalized_query and normalized_query not in _release_search_blob(release):
            continue
        filtered.append(release)
    return filtered


def sort_releases(releases: list[dict[str, Any]], sort: str) -> list[dict[str, Any]]:
    descending = sort.startswith("-")
    field = sort[1:] if descending else sort

    def comparator(left: dict[str, Any], right: dict[str, Any]) -> int:
        return _compare_releases(left, right, field, descending)

    return sorted(releases, key=cmp_to_key(comparator))


def _release_search_blob(release: dict[str, Any]) -> str:
    series = release.get("series")
    publisher = release.get("publisher")
    values = [
        release.get("display_title"),
        release.get("title"),
        release.get("issue_number"),
        series.get("title") if isinstance(series, dict) else None,
        publisher.get("name") if isinstance(publisher, dict) else None,
        release.get("binding_label"),
    ]
    for listing in release.get("_discovery_releases", []):
        values.extend([listing.get("title"), listing.get("display_title")])
    return " ".join(_normalize_text(value) for value in values)


def _compare_releases(
    left: dict[str, Any],
    right: dict[str, Any],
    field: str,
    descending: bool,
) -> int:
    if field == "date":
        primary = _compare_optional_date(
            _coerced_store_date(left),
            _coerced_store_date(right),
            descending=descending,
        )
    elif field == "issue":
        primary = _compare_optional_number(
            parse_float(left.get("issue_number")),
            parse_float(right.get("issue_number")),
            descending=descending,
        )
    elif field == "publisher":
        primary = _compare_text(
            _release_publisher_name(left),
            _release_publisher_name(right),
            descending=descending,
        )
    elif field == "pulls":
        primary = _compare_optional_number(
            float(_release_community_count(left, "pull")),
            float(_release_community_count(right, "pull")),
            descending=descending,
        )
    elif field == "rating":
        primary = _compare_optional_number(
            parse_float(left.get("community_rating")),
            parse_float(right.get("community_rating")),
            descending=descending,
        )
    elif field == "price":
        primary = _compare_optional_number(
            parse_float(left.get("price")),
            parse_float(right.get("price")),
            descending=descending,
        )
    elif field == "variants":
        primary = _compare_optional_number(
            float(parse_int(left.get("variant_count")) or 0),
            float(parse_int(right.get("variant_count")) or 0),
            descending=descending,
        )
    else:
        primary = _compare_text(
            _release_title_sort_value(left),
            _release_title_sort_value(right),
            descending=descending,
        )

    if primary != 0:
        return primary

    return _compare_text(
        _release_title_sort_value(left),
        _release_title_sort_value(right),
        descending=False,
    )


def _coerced_store_date(release: dict[str, Any]) -> date | None:
    parsed_date = parse_date(release.get("store_date"))
    return parsed_date if isinstance(parsed_date, date) else None


def _release_title_sort_value(release: dict[str, Any]) -> str:
    return _normalize_text(release.get("display_title") or release.get("title"))


def _compare_optional_date(
    left: date | None,
    right: date | None,
    *,
    descending: bool,
) -> int:
    if left is None and right is None:
        return 0
    if left is None:
        return 1
    if right is None:
        return -1
    if left < right:
        return 1 if descending else -1
    if left > right:
        return -1 if descending else 1
    return 0


def _compare_optional_number(
    left: float | None,
    right: float | None,
    *,
    descending: bool,
) -> int:
    if left is None and right is None:
        return 0
    if left is None:
        return 1
    if right is None:
        return -1
    if left < right:
        return 1 if descending else -1
    if left > right:
        return -1 if descending else 1
    return 0


def _compare_text(left: str, right: str, *, descending: bool) -> int:
    if left < right:
        return 1 if descending else -1
    if left > right:
        return -1 if descending else 1
    return 0


def release_publisher_label(release: dict[str, Any]) -> str:
    publisher = release.get("publisher")
    name = publisher.get("name") if isinstance(publisher, dict) else ""
    return str(name).strip() if name else ""


def _release_publisher_name(release: dict[str, Any]) -> str:
    return _normalize_text(release_publisher_label(release))


def _release_community_count(release: dict[str, Any], key: str) -> int:
    counts = release.get("community_counts")
    if not isinstance(counts, dict):
        return 0
    return parse_int(counts.get(key)) or 0


def week_view(value: object) -> object:
    if not isinstance(value, dict):
        return value
    week = dict(value)
    if "store_date" in week:
        week["store_date"] = parse_date(week["store_date"])
    if "issues" in week and isinstance(week["issues"], list):
        releases = _supported_release_values(week["issues"])
        raw_count = len(releases)
        week["issues"] = release_list_view(releases)
        week["count"] = len(week["issues"])
        week["variant_rows_hidden"] = raw_count - len(week["issues"])
    return week


def _current_week_release_values(
    values: list[object],
    store_date: date | None,
) -> list[dict[str, Any]]:
    releases = _supported_release_values(values)
    if store_date is None:
        return releases
    return [release for release in releases if parse_date(release.get("store_date")) == store_date]


def _supported_release_values(values: list[object]) -> list[dict[str, Any]]:
    releases: list[dict[str, Any]] = []
    for value in values:
        release = release_view(value)
        if not isinstance(release, dict):
            continue
        releases.append(release)
    return releases


def upcoming_release_list_view(weeks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    releases: list[dict[str, Any]] = []
    for week in weeks:
        week_store_date = week.get("store_date")
        issues = week.get("issues", [])
        if not isinstance(issues, list):
            continue
        for issue in issues:
            if not isinstance(issue, dict):
                continue
            release = dict(issue)
            release["store_date"] = parse_date(release.get("store_date") or week_store_date)
            releases.append(release)
    releases.sort(key=_release_store_date_sort_key)
    return releases


def release_list_view(values: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[object, ...], list[dict[str, Any]]] = {}
    passthrough: list[dict[str, Any]] = []
    for release in values:
        key = _release_group_key(release)
        if key is None:
            passthrough.append(release)
            continue
        grouped.setdefault(key, []).append(release)

    releases = [_primary_release(group) for group in grouped.values()]
    ambiguous = ambiguous_primary_ids(values)
    if ambiguous:
        for row in releases:
            if primary_id(row) in ambiguous:
                row["_ambiguous_primary"] = True
    releases.extend(passthrough)
    return releases


def _release_store_date_sort_key(release: dict[str, Any]) -> tuple[str, str]:
    store_date = parse_date(release.get("store_date"))
    date_value = store_date.isoformat() if isinstance(store_date, date) else ""
    return (date_value, _normalize_text(release.get("display_title") or release.get("title")))


def release_view(value: object) -> object:
    if not isinstance(value, dict):
        return value
    release = dict(value)
    release["locg_url"] = _edition_link(release.get("locg_url"), release.get("locg_issue_id"))
    price = parse_float(release.get("price"))
    release["price"] = price if price is not None and isfinite(price) and price >= 0 else None
    release["price_label"] = _price_label(release["price"], release.get("currency"))
    if "store_date" in release:
        release["store_date"] = parse_date(release["store_date"])
    return release


def _edition_link(url: object, release_id: object) -> str | None:
    return url if isinstance(url, str) and release_base_id(url, release_id) else None


def _price_label(price: float | None, currency: object) -> str | None:
    if price is None:
        return None
    code = currency.strip().upper() if isinstance(currency, str) else ""
    amount = f"{price:.2f}"
    if code == "USD":
        return f"${amount}"
    if len(code) == 3 and code.isascii() and code.isalpha():
        return f"{code} {amount}"
    return amount


def _release_group_key(release: dict[str, Any]) -> tuple[object, ...] | None:
    if release.get("locg_issue_id") is not None:
        edition = edition_of(release)
        day = _normalize_text(release.get("store_date"))
        return ("locg", edition, day) if edition and day else None
    # Legacy summaries without listing IDs have no canonical edition URL.
    series = release.get("series")
    series_id = series.get("locg_series_id") if isinstance(series, dict) else None
    series_title = series.get("title") if isinstance(series, dict) else None
    issue_number = _normalize_text(release.get("issue_number"))
    store_date = _normalize_text(release.get("store_date"))
    if series_id is not None and issue_number:
        return ("series_id", series_id, issue_number, store_date)
    if series_title and issue_number:
        return ("series_title", _normalize_text(series_title), issue_number, store_date)
    title = _normalize_text(release.get("title"))
    if title:
        return ("title", title, store_date)
    return None


def series_action_source(release: dict[str, Any]) -> dict[str, Any]:
    """Bind series actions to an actual cache row, never a synthetic parent."""
    group = release.get("_discovery_releases")
    if not isinstance(group, list):
        return release
    parents = {parent for item in group if (parent := release_series_id(item))}
    if len(parents) > 1:
        raise WhatsNewSelectionError("These covers disagree about the series.")
    if parents and not release_series_id(release):
        return next(
            (item for item in group if release_series_id(item) and selectable_release_id(item)),
            release,
        )
    return release


def _primary_release(group: list[dict[str, Any]]) -> dict[str, Any]:
    edition = edition_of(group[0])
    if edition:
        primary = next((row for row in group if primary_id(row)), group[0])
    else:
        primary = next((row for row in group if _is_primary_cover(row)), group[0])
    release = dict(primary)
    if len(group) > 1:
        release["_discovery_releases"] = group
    if edition:
        release["binding_label"] = edition.binding_label
        release["variant_only"] = not primary_id(primary)
        release["additional_printing"] = bool(edition.printing)
        listed = len({item["locg_issue_id"] for item in group if not primary_id(item)})
    else:
        listed = len(group) - 1
    existing_variant_count = parse_int(release.get("variant_count")) or 0
    release["variant_count"] = max(existing_variant_count, listed)
    release["variant_rows_hidden"] = len(group) - 1
    return release


def _is_primary_cover(release: dict[str, Any]) -> bool:
    title = _normalize_text(release.get("title"))
    display_title = _normalize_text(release.get("display_title"))
    return not (_looks_like_variant(title) or _looks_like_variant(display_title))


def _looks_like_variant(value: str) -> bool:
    variant_terms = (
        " variant",
        " virgin",
        " foil",
        " cover b",
        " cover c",
        " cover d",
        " cover e",
        " cover f",
        " cover g",
        " cover h",
        " exclusive",
        " incentive",
    )
    return any(term in f" {value}" for term in variant_terms)


def parse_date(value: object) -> object:
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return value
    return value


def parse_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        try:
            return float(value)
        except OverflowError:
            return None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            return float(stripped)
        except ValueError:
            return None
    return None


def parse_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            return int(stripped)
        except ValueError:
            return None
    return None


def _normalize_text(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip().lower()
