"""Preserve the printed date and index only calendar components actually known."""

import re
from dataclasses import dataclass
from datetime import date
from typing import Literal

_MONTHS = {
    alias: index
    for index, name in enumerate(
        [
            "january",
            "february",
            "march",
            "april",
            "may",
            "june",
            "july",
            "august",
            "september",
            "october",
            "november",
            "december",
        ],
        start=1,
    )
    for alias in (name, name[:3])
}
_MONTHS["sept"] = 9


@dataclass(frozen=True)
class PublicationDate:
    iso: str | None
    precision: Literal["day", "month", "year", "text"]
    uncertain: bool


def parse_publication_date(label: str) -> PublicationDate:
    """Keep unstructured labels (including seasons and ranges) without guessing a date."""
    if not 1 <= len(label) <= 255 or not label.isprintable() or label != label.strip():
        raise ValueError("Invalid publication date label")
    text = label.removesuffix("?").rstrip()
    uncertain = "?" in label
    if not text or not any(char.isalnum() for char in text):
        raise ValueError("Missing publication date")
    if match := re.fullmatch(r"([0-9]{4})(?:-([0-9]{2})(?:-([0-9]{2}))?)?", text):
        year, month, day = match.groups()
    elif re.fullmatch(r"[0-9]{4}-[0-9]{1,2}(?:-[0-9]{1,2})?", text):
        raise ValueError("Use a zero-padded month and day")
    else:
        named = re.fullmatch(
            r"(?:([0-9]{1,2}) )?([A-Za-z]+)\.?(?: ([0-9]{1,2}),?)? ([0-9]{4})", text
        )
        if not named or (named[1] and named[3]) or named[2].lower() not in _MONTHS:
            return PublicationDate(None, "text", uncertain)
        year, month, day = named[4], str(_MONTHS[named[2].lower()]), named[1] or named[3]
    # Validate only the known components; never store a default month or day.
    if not int(year) or (month and not 1 <= int(month) <= 12):
        raise ValueError("Invalid publication year or month")
    if not month:
        return PublicationDate(year, "year", uncertain)
    if not day:
        return PublicationDate(f"{year}-{int(month):02d}", "month", uncertain)
    return PublicationDate(date(int(year), int(month), int(day)).isoformat(), "day", uncertain)


def gcd_publication_date(label: object, key: object) -> str | None:
    """Prefer GCD's printed label. Only use an explicitly partial key as a fallback."""
    if label is not None and not isinstance(label, str):
        return None
    if label and not label.isprintable():
        return None
    text = label.strip() if label else ""
    if not text:
        if not isinstance(key, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-00", key):
            return None
        text = key[:4] if key.endswith("-00-00") else key[:7]
    try:
        parse_publication_date(text)
    except ValueError:
        return None
    return text
