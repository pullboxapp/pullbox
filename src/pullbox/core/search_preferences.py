"""Shared defaults and validation for publication-aware acquisition settings."""

from __future__ import annotations

import json

PUBLICATION_LABELS = {
    "issue": "Single issue",
    "annual": "Annual",
    "special": "Special",
    "one_shot": "One-shot",
    "volume": "Volume",
    "tpb": "Trade paperback",
    "hc": "Hardcover",
    "omnibus": "Omnibus",
    "gn": "Graphic novel",
    "ogn": "Original graphic novel",
    "deluxe": "Deluxe edition",
    "compendium": "Compendium",
}
DEFAULT_TYPE_THRESHOLDS = {
    key: "medium" if key == "issue" else "high" for key in PUBLICATION_LABELS
}
DEFAULT_IGNORED_PHRASES = (
    "covers only,cover only,extras only,extra pages only,preview,sampler,ashcan,poster,"
    "blank cover only,noir edition,dc go edition"
)


def parse_thresholds(value: str) -> dict[str, str]:
    """Accept partial overrides, but never ignore a misspelled rule."""
    try:
        rules = json.loads(value)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Enter a valid set of auto-grab thresholds.") from exc
    if not isinstance(rules, dict) or any(
        key not in PUBLICATION_LABELS or level not in ("never", "high", "medium", "low")
        for key, level in rules.items()
    ):
        raise ValueError("Choose High, Medium, Low or Never for each publication.")
    return rules


def publication_thresholds(value: str, defaults: dict[str, str] | None = None) -> dict[str, str]:
    """Keep manual review available if an older stored policy cannot be read."""
    try:
        overrides = parse_thresholds(value)
    except ValueError:
        return dict.fromkeys(PUBLICATION_LABELS, "never")
    return {**(DEFAULT_TYPE_THRESHOLDS if defaults is None else defaults), **overrides}
