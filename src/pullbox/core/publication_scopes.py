"""Resolve physical series descriptions without guessing an issue's cover."""

import re
from collections.abc import Callable, Iterable


def scoped_defaults(
    parts: Iterable[str],
    cover: str,
    interior: str,
    choice: Callable[[str, str], str | None],
) -> dict[str, str]:
    candidates: dict[str, set[str]] = {cover: set(), interior: set()}
    blocked: set[str] = set()
    for part in parts:
        if not part:
            continue
        both = re.fullmatch(r"(.+?) covers? (?:and|&) interiors?", part)
        field = cover if re.search(r" covers?$", part) else interior
        for key in candidates if both else (field,):
            value = choice(key, both[1] if both else part)
            if value and value != "Unknown":
                candidates[key].add(value)
                continue
            # An unrecognized qualifier can invalidate an otherwise valid fragment.
            # Restrict it to a single side only if the qualifier names that side.
            if both:
                blocked.add(key)
            elif re.search(r"\bcovers?\b", part) and not re.search(r"\binteriors?\b", part):
                blocked.add(cover)
            elif re.search(r"\b(interiors?|paper)\b", part) and not re.search(r"\bcovers?\b", part):
                blocked.add(interior)
            else:
                return {}
    return {
        key: next(iter(values))
        for key, values in candidates.items()
        if len(values) == 1 and key not in blocked
    }
