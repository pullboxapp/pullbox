"""Issue trim sizes. Never derive a measurement from a catalog format name."""

import re
import unicodedata

US_COMIC_SIZES = tuple(f"Standard {age} Age US" for age in ("Golden", "Silver", "Bronze", "Modern"))
NAMED_SIZES = (
    *US_COMIC_SIZES,
    "Standard US",
    "Magazine",
    "Digest",
    "Album",
    "Tankobon",
    "A3",
    "A4",
    "A5",
    "A6",
    "B5",
    "B6",
)
_NAMES = {
    **{label.casefold(): label for label in NAMED_SIZES},
    "standard magazine size": "Magazine",
    "magazine size": "Magazine",
    "digest size": "Digest",
    "albumformaat": "Album",
    "tank\u014dbon": "Tankobon",
}
_VULGAR = re.compile("[\u00bc-\u00be\u2150-\u215e]")
_UNITS = {
    '"': "in",
    "\u2033": "in",
    "\u201d": "in",
    "inch": "in",
    "inches": "in",
    "in": "in",
    "cm": "cm",
    "mm": "mm",
}
_SIDE = re.compile(
    r"(?P<number>(?:[0-9]+[ -])?[0-9]+/[0-9]+|[0-9]+(?:[.,][0-9]+)?)"
    r' *(?:(?P<unit>"|\u2033|\u201d|inches|inch|in|cm|mm)\.?)?'
)


def named_size(text: str) -> str | None:
    return _NAMES.get(re.sub(r"\bu\.? ?s\.?$", "us", text.casefold()))


def _side(raw: str) -> tuple[str, str] | None:
    match = _SIDE.fullmatch(" ".join(raw.split()))
    if not match:
        return None
    number = match["number"].replace(",", ".").replace("-", " ")
    if "/" in number:
        numerator, denominator = number.split()[-1].split("/")
        if not int(denominator) or not int(numerator):
            return None
    elif not number.strip("0."):
        return None
    return number, _UNITS.get(match["unit"], "")


def normalize_dimensions(raw: str | None) -> str | None:
    if not raw or len(raw) > 255 or not raw.isprintable():
        return None
    text = " ".join(raw.casefold().split())
    if label := named_size(text):
        return label
    # Expand single fraction glyphs before tokenizing so 6 + 5/8 never becomes
    # 65/8. Keep digits as text: binary floats would lose precision or scale.
    text = _VULGAR.sub(lambda m: " " + unicodedata.normalize("NFKC", m[0]), text)
    parts = re.split(r"x|\u00d7|\bby\b", text.replace("\u2044", "/"))
    if len(parts) != 2:
        return None
    width, height = map(_side, parts)
    if not width or not height or not (width[1] or height[1]):
        return None
    w, wu = width
    h, hu = height
    measurement = f"{w} {wu} x {h} {hu}" if wu and hu and wu != hu else f"{w} x {h} {wu or hu}"
    return measurement if len(measurement) <= 255 else None
