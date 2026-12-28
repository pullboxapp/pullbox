"""Shared, I/O-free vocabulary for library path and filename templates."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pullbox.core.publication import publication_label
from pullbox.schemas.publication import PublicationFacts

if TYPE_CHECKING:
    from collections.abc import Mapping

# Stable on-disk order, independent of the user's metadata priority.
NAMING_PROVIDERS = (
    ("comicvine", "ComicVine", "cv"),
    ("gcd", "Gcd", "gcd"),
    ("metron", "Metron", "met"),
    ("locg", "Locg", "locg"),
)
NAMING_TYPE_DISPLAY_NAMES: dict[str, str] = {
    "issue": "",
    "standard": "",
    "annual": "Annual",
    "tpb": "TPB",
    "collection": "Collection",
    "volume": "Vol",
    "omnibus": "Omnibus",
    "compendium": "Compendium",
    "gn": "GN",
    "ogn": "OGN",
    "graphic_novel": "GN",
    "hc": "HC",
    "hardcover": "HC",
    "one_shot": "One-Shot",
    "special": "Special",
    "deluxe": "Deluxe",
}
_SHORT = {
    "hardcover": "HC",
    "hardback": "HC",
    "trade_paperback": "TPB",
    "softcover": "SC",
    "paperback": "PB",
    "graphic_novel": "GN",
    "original_graphic_novel": "OGN",
    "volume": "Vol",
}
_LONG = {
    "hc": "Hardcover",
    "tpb": "Trade Paperback",
    "gn": "Graphic Novel",
    "ogn": "Original Graphic Novel",
    "squarebound": "Square Bound",
}
_LABELS = {"PublicationType", "PublishingFormat", "Binding", "Construction", "EditionType"}


def _id_tokens(entity: str) -> set[str]:
    return {entity + "Ids"} | {
        name + entity + "Id" + suffix for _, name, _ in NAMING_PROVIDERS for suffix in ("", ":raw")
    }


def _labels(names: set[str]) -> set[str]:
    return {name + suffix for name in names for suffix in ("", ":short", ":long")}


SERIES_TOKENS = (
    {"Publisher", "Series", "Year", "ComicVineId", "Language", "Country", "Imprint"}
    | _labels(_LABELS | {"Type"})
    | _id_tokens("Series")
)
FILE_TOKENS = (
    (SERIES_TOKENS - {"ComicVineId"})
    | _id_tokens("Issue")
    | _labels({"IssueDesignation", "VolumeDesignation"})
    | {
        "Issue",
        "Issue:03d",
        "Volume",
        "Volume:02d",
        "VolumeNumber",
        "VolumeNumber:02d",
        "IssueTitle",
        "Title",
        "Edition",
        "AlternativeIssueNumber",
        "Printing",
        "CoverYear",
        "StoreDate",
        "StoreYear",
        "ISBN",
        "UPC",
    }
)
_TOKEN = re.compile(r"\{([^{}]+)\}")
_VOLUME_PREFIX = re.compile(
    r"^(vol(?:ume)?\.?|book|part)\s+0*([0-9]+)(?:\s*[:\-\u2013\u2014]\s*(.+))?$", re.I
)
_NUMBERED_EDITION = re.compile(
    r"\b(deluxe|compendium|omnibus)(?:\s+edition)?(?:\s+(?:hc|tpb))?\s+([0-9]{1,6})$",
    re.I,
)


def naming_field_options(tokens: set[str]) -> list[dict[str, str]]:
    """Build the editor vocabulary from the renderer's allowed substitutions."""
    labels = {
        "Series": "Series title",
        "Year": "Series start year",
        "SeriesIds": "All verified series IDs",
        "IssueIds": "All verified issue IDs",
        "Issue": "Issue number",
        "Title": "Issue title",
        "Type": "Naming type",
        "Volume": "Volume number",
        "ComicVineId": "Comic Vine series ID (legacy, Unknown if missing)",
    }
    for _, provider, prefix in NAMING_PROVIDERS:
        name = {"ComicVine": "Comic Vine", "Gcd": "GCD", "Locg": "LOCG"}.get(provider, provider)
        for entity in ("Series", "Issue"):
            key = provider + entity + "Id"
            labels[key] = f"{name} {entity.lower()} ID [{prefix}-123]"
            labels[key + ":raw"] = f"{name} {entity.lower()} ID (number only)"
    # Keep accepted aliases and the retired, empty Edition token out of the picker.
    options = []
    for key in sorted(tokens - {"Edition", "IssueTitle", "VolumeNumber", "VolumeNumber:02d"}):
        base, _, fmt = key.partition(":")
        readable = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", base)
        if readable not in {"ISBN", "UPC"}:
            readable = readable.capitalize()
        description = labels.get(base, readable)
        if fmt in {"short", "long", "02d", "03d"}:
            description += " (" + {"02d": "01", "03d": "001"}.get(fmt, fmt) + ")"
        options.append(
            {"value": "{" + key + "}", "label": labels.get(key, description) + "  {" + key + "}"}
        )
    # Group formats under the default substitution; tagged IDs precede bare numbers.
    return sorted(options, key=lambda opt: opt["value"][1:-1].partition(":"))


@dataclass(slots=True)
class NamingDiagnostics:
    """Only the optional preview collector records missing substitutions."""

    missing: set[str] = field(default_factory=set)
    truncated: bool = False

    def check(self, template: str, values: Mapping[str, str]) -> None:
        for key in _TOKEN.findall(template):
            base = key.partition(":")[0]
            if base == "Type":  # Standard issues deliberately have no type suffix.
                continue
            value = values.get(key)
            if not value or (base in {"Year", "Publisher", "ComicVineId"} and value == "Unknown"):
                self.missing.add(base)


def label(code: str, *, short: bool = False) -> str:
    if short and code in _SHORT:
        return _SHORT[code]
    return _LONG.get(code, publication_label(code))


@dataclass(frozen=True, slots=True)
class NamingMetadata:
    """A projection of accepted values, never a change to the underlying issue."""

    facts: PublicationFacts = field(default_factory=PublicationFacts)
    series_ids: Mapping[str, str] = field(default_factory=dict)
    issue_ids: Mapping[str, str] = field(default_factory=dict)
    fields: Mapping[str, str] = field(default_factory=dict)
    collection_count: int = 0

    def volume(self, kind: str, issue: str, source_stem: str) -> int | None:
        if self.facts.volume_number:
            return self.facts.volume_number
        if not re.fullmatch(r"[0-9]{1,9}", issue) or int(issue) == 0:
            return None
        number = int(issue)
        if self.collection_count > 1 or kind == "volume":
            return number
        # A numbered "Compendium 1" is different from an unnumbered book
        # filed under library #1. Never infer an ordinal from a year or ID.
        match = _NUMBERED_EDITION.search(source_stem)
        if (
            match
            and match[1].casefold() == kind
            and int(match[2]) == number
            and not 1800 <= number <= 2199
        ):
            return number
        return None

    def naming_type(self, fallback: str) -> str:
        p = self.facts
        if p.issue_designation in {"annual", "special"}:
            return p.issue_designation
        if fallback in {"annual", "special"} and not p.issue_designation:
            return fallback
        for edition in ("omnibus", "compendium", "original_graphic_novel"):
            if edition in p.edition_types:
                return "ogn" if edition == "original_graphic_novel" else edition
        if p.publication_type == "graphic_novel":
            if self.collection_count > 1 or p.volume_number:
                return "volume"
            return "ogn" if fallback == "ogn" else "gn"
        if p.publication_type == "collected_edition":
            if fallback in {"omnibus", "compendium", "deluxe"}:
                return fallback
            if self.collection_count > 1 or p.volume_number or fallback == "volume":
                return "volume"
            if p.binding == "hardcover":
                return "hc"
            if p.binding == "trade_paperback":
                return "tpb"
            return fallback if fallback in {"hc", "tpb"} else "collection"
        if p.publishing_format == "one_shot":
            return "one_shot"
        if p.issue_designation == "regular":
            return "issue"
        return fallback

    def tokens(self) -> dict[str, str]:
        output = dict(self.fields)
        for entity, ids in (("Series", self.series_ids), ("Issue", self.issue_ids)):
            tags = []
            for namespace, name, prefix in NAMING_PROVIDERS:
                number = ids.get(namespace, "")
                if not re.fullmatch(r"[1-9][0-9]*", number):
                    continue
                tag = f"[{prefix}-{number}]"
                key = name + entity + "Id"
                output[key] = tag
                output[key + ":raw"] = number
                tags.append(tag)
            output[entity + "Ids"] = " ".join(tags)
        p = self.facts
        for key, codes in {
            "PublicationType": (p.publication_type,),
            "PublishingFormat": (p.publishing_format,),
            "IssueDesignation": (p.issue_designation,),
            "VolumeDesignation": (p.volume_designation,),
            "Binding": (p.binding,),
            "EditionType": p.edition_types,
            "Construction": (p.construction,),
        }.items():
            for suffix in ("", ":short", ":long"):
                output[key + suffix] = " ".join(
                    label(code, short=suffix == ":short") for code in codes if code
                )
        return output


def distinct_title(title: str, template: str, values: Mapping[str, str], volume: int | None) -> str:
    """Drop only labels repeated elsewhere in this particular rendering."""
    tokens = set(_TOKEN.findall(template))
    # Some catalogs use "HC/TPB" as the entire title for either binding.
    binding = values.get("Binding:short", "").casefold()
    compound = len(title.split("/")) == 2 and {
        {"trade paperback": "tpb", "hardcover": "hc"}.get(
            part.strip().casefold(), part.strip().casefold()
        )
        for part in title.split("/")
    } == {"tpb", "hc"}
    for key in {k.partition(":")[0] for k in tokens} & {
        "Type",
        "Binding",
        "PublicationType",
        "EditionType",
    }:
        short = values.get(key + ":short", "").casefold()
        long = values.get(key + ":long", "").casefold()
        if title.casefold() in (short, long):
            return ""
        if compound and binding in {"tpb", "hc"} and binding in short.split():
            return ""
        # A compound label (OGN HC) can repeat either of its complete parts.
        for code, abbreviation in _SHORT.items():
            if abbreviation.casefold() in short.split() and title.casefold() in (
                abbreviation.casefold(),
                label(code).casefold(),
            ):
                return ""
    if volume and tokens & {"Volume", "Volume:02d", "VolumeNumber", "VolumeNumber:02d"}:
        match = _VOLUME_PREFIX.fullmatch(title)
        if match and match[2] == str(volume):
            kind = match[1].casefold().rstrip(".")
            designation = values.get("VolumeDesignation", "").casefold()
            if kind in {"vol", "volume"} or kind == designation:
                return match[3] or ""
    return title


def render_tokens(template: str, values: Mapping[str, str], allowed: set[str]) -> str:
    """Substitute once: braces in a supplied title are data, never instructions."""

    def replace(match: re.Match[str]) -> str:
        key = match[1]
        if key not in allowed:
            return match[0]
        return values.get(key, "")

    # Remove an optional field's separator, not punctuation in a title or a tag.
    template = re.sub(
        r" +[-\u2013\u2014] +\{([^{}]+)\}",
        lambda m: "" if m[1] in allowed and not values.get(m[1]) else m[0],
        template,
    )
    return _TOKEN.sub(replace, template)


def has_provider_ids(template: str, values: Mapping[str, str]) -> bool:
    return any("Id" in k and values.get(k) for k in _TOKEN.findall(template))
