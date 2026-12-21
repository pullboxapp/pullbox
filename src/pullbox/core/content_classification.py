"""Classify provider entries without changing their original type labels."""

import re
from typing import Literal

type ContentKind = Literal["story", "preview", "supplement"]
type LocgKind = ContentKind | Literal["unclassified"]


def locg_kind(label: str) -> LocgKind:
    kind = label.strip().casefold()
    if kind in {"", "unknown", "unclassified"}:
        return "unclassified"
    if kind in {"story", "story (recolor / remaster)"}:
        return "story"
    return "preview" if re.search(r"\b(excerpt|preview|sampler)\b", label, re.I) else "supplement"


def gcd_kind(label: str) -> ContentKind:
    kind = label.strip().casefold()
    if kind in {"comic story", "story"}:
        return "story"
    if kind in {"preview", "preview (from the publisher)", "story excerpt"}:
        return "preview"
    return "supplement"
