"""Presentation only: never change the search text or selection identity."""

import re
from collections.abc import Callable
from dataclasses import dataclass

RESULTS_PER_PAGE = 20
FILTER_HEADER = "X-Pullbox-Filter-Results"
EXPIRED_SEARCH = "These results have expired. Search again to filter them."


def title_key(title: object) -> tuple[str | int, ...]:
    text = re.sub(r"^(the|an|a)\s+", "", str(title or "").strip().casefold())
    # Split on digit runs so that every odd position compares numbers, never strings.
    return tuple(int(part) if i % 2 else part for i, part in enumerate(re.split(r"(\d+)", text)))


@dataclass(frozen=True)
class ResultYears:
    selected: str
    options: list[tuple[str, str]]


def filter_years[T](
    rows: list[T], requested: str, year_of: Callable[[T], int | None]
) -> tuple[list[T], ResultYears]:
    years = {year_of(row) for row in rows}
    options = [("", "All years")]
    for year in sorted((n for n in years if n), reverse=True):
        options.append((str(year), str(year)))
    if None in years or 0 in years:
        options.append(("unknown", "Unknown"))
    selected = requested if any(requested == key for key, _ in options) else ""
    if selected:
        rows = [row for row in rows if str(year_of(row) or "unknown") == selected]
    return rows, ResultYears(selected, options)
