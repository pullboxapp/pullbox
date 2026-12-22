"""Issue colors, their lossy ComicInfo representation and historical series hints."""

import re
from enum import StrEnum

from pullbox.core.comicinfo_text import ColorFlag


class PublicationColor(StrEnum):
    FULL = "full_color"
    BLACK_AND_WHITE = "black_and_white"
    GRAYSCALE = "grayscale"
    TWO_COLOR = "two_color"
    MIXED = "mixed"
    UNKNOWN = "unknown"
    NOT_BLACK_AND_WHITE = "not_black_and_white"


COLOR_LABELS: dict[str, str] = {
    PublicationColor.FULL: "Full Color",
    PublicationColor.BLACK_AND_WHITE: "Black and White",
    PublicationColor.GRAYSCALE: "Grayscale",
    PublicationColor.TWO_COLOR: "Two-Color",
    PublicationColor.MIXED: "Mixed",
    PublicationColor.UNKNOWN: "Unknown",
}
COLOR_OPTIONS = {
    "cover_color": COLOR_LABELS,
    "interior_color": {**COLOR_LABELS, "not_black_and_white": "Color (unspecified)"},
}
FLAG_COLORS = {
    ColorFlag.YES: PublicationColor.BLACK_AND_WHITE,
    ColorFlag.NO: PublicationColor.NOT_BLACK_AND_WHITE,
    ColorFlag.UNKNOWN: PublicationColor.UNKNOWN,
}


def comicinfo_flag(color: str | None) -> ColorFlag | None:
    if color is None:
        return None
    if color == PublicationColor.UNKNOWN:
        return ColorFlag.UNKNOWN
    if color in {PublicationColor.BLACK_AND_WHITE, PublicationColor.GRAYSCALE}:
        return ColorFlag.YES
    return ColorFlag.NO


def interior_color(
    color: PublicationColor | None, flag: ColorFlag | None
) -> PublicationColor | None:
    # Never invent a specific palette from a legacy No. Preserve more detail
    # when a synchronized binary flag agrees with an explicit issue choice.
    if color and comicinfo_flag(color) == flag:
        return color
    return FLAG_COLORS.get(flag) if flag else None


_LABELS = {
    "color": PublicationColor.FULL,
    "full color": PublicationColor.FULL,
    "four color": PublicationColor.FULL,
    "4 color": PublicationColor.FULL,
    "black and white": PublicationColor.BLACK_AND_WHITE,
    "b and w": PublicationColor.BLACK_AND_WHITE,
    "grayscale": PublicationColor.GRAYSCALE,
    "two color": PublicationColor.TWO_COLOR,
    "2 color": PublicationColor.TWO_COLOR,
    "duotone": PublicationColor.TWO_COLOR,
    "mixed": PublicationColor.MIXED,
    "black and white with some color": PublicationColor.MIXED,
}


def series_color_hints(description: str | None) -> dict[str, str]:
    """Scope explicit statements; an unqualified series label never describes a cover."""
    text = (description or "").casefold().replace("colour", "color").replace("grey", "gray")
    text = " ".join(text.replace("-", " ").replace("&", " and ").split())
    candidates: dict[str, set[str]] = {}
    text = re.sub(r"\bcovers? with (?=.+ interiors?$)", "cover; ", text)
    for part in re.split(r"[;,]", text):
        match = re.fullmatch(r"(.+?) (cover|interior)s?", part.strip())
        name, scope = match.groups() if match else (part.strip(), "interior")
        if color := _LABELS.get(name):
            candidates.setdefault(f"{scope}_color", set()).add(COLOR_LABELS[color])
    return {key: next(iter(labels)) for key, labels in candidates.items() if len(labels) == 1}
