"""Read descriptive metadata from one verified LOCG series, never its issue blurbs."""

import re
from importlib import import_module
from typing import Any

from pullbox.providers.metadata.locg import SeriesHit, SeriesOverview
from pullbox.providers.metadata.locg_contents import MAX_DESCRIPTION

_LANGUAGES = {
    "english": "en",
    "french": "fr",
    "spanish": "es",
    "german": "de",
    "italian": "it",
    "dutch": "nl",
    "portuguese": "pt",
    "japanese": "ja",
    "chinese": "zh",
    "korean": "ko",
    "swedish": "sv",
    "danish": "da",
    "finnish": "fi",
    "norwegian": "no",
    "polish": "pl",
    "russian": "ru",
    "turkish": "tr",
    "arabic": "ar",
    "greek": "el",
    "czech": "cs",
}


def _text(node: Any) -> str:
    return " ".join(node.text(separator=" ").split())


def _labels(text: str, age: str = "") -> str | None:
    names: dict[str, str] = {}
    for part in (*text.split(","), age):
        name = part.strip()
        if name:
            if len(name) > 255:
                return None
            names.setdefault(name.casefold(), name)
    return "\n".join(names.values()) if 0 < len(names) <= 128 else None


def _synopsis(tree: Any, title: str, publisher: str | None) -> str | None:
    sections = tree.css("#series-summary-copy")
    if len(sections) != 1:
        return None
    section = sections[0]
    copy = "\n\n".join(line for p in section.css("p") if (line := _text(p))) or _text(section)
    # Do not let generated placeholder text occupy a real synopsis slot.
    generic = f"{title} is a comic book series"
    if (
        not copy
        or len(copy) > MAX_DESCRIPTION
        or copy.rstrip(".").casefold()
        in {generic.casefold(), f"{generic} by {publisher}".casefold()}
    ):
        return None
    return copy


def parse_series(raw: bytes, series_id: int, slug: str) -> SeriesHit | None:
    tree = import_module("selectolax.parser").HTMLParser(raw)
    expected = f"https://leagueofcomicgeeks.com/comics/series/{series_id}/{slug}"
    links = [
        (node.attributes.get(attr) or "").rstrip("/")
        for selector, attr in (
            ('link[rel="canonical"]', "href"),
            ('meta[property="og:url"]', "content"),
        )
        for node in tree.css(selector)
    ]
    headings = tree.css(".page-details h1")
    intros = tree.css(".page-details .header-intro")
    if set(links) != {expected} or len(headings) != 1 or len(intros) != 1:
        return None
    title = _text(headings[0])
    if not title or len(title) > 500:
        return None
    intro = intros[0]
    anchors = intro.css("a")
    publisher = _text(anchors[0]) if len(anchors) == 1 else None
    years = re.fullmatch(
        r"(\d{4})(?:\s*[-\u2013\u2014]\s*(\d{4}|Present))?",
        _text(intro).split("\u00b7")[-1].strip(),
        re.I,
    )
    start = int(years[1]) if years else None
    end = int(years[2]) if years and (years[2] or "").isdigit() else None
    fields: dict[str, str] = {}
    for row in tree.css("#overview-tab .row"):
        cells = [child for child in row.iter() if child.tag == "div"]
        if len(cells) == 2:
            key = _text(cells[0]).casefold()
            fields[key] = _text(cells[1]) if key not in fields else ""
    age = re.sub(
        r"\s*\(\d{4}\s*[-\u2013\u2014]\s*(?:\d{4}|present)\)$",
        "",
        fields.get("comic age", ""),
        flags=re.I,
    )
    return SeriesHit(
        id=series_id,
        slug=slug,
        title=title,
        year=start,
        publisher=publisher if publisher and len(publisher) <= 255 else None,
        overview=SeriesOverview(
            description=_synopsis(tree, title, publisher),
            year_end=end if start and end and end >= start else None,
            language=_LANGUAGES.get(fields.get("language", "").casefold()),
            genres=_labels(fields.get("genres", "")),
            keywords=_labels(
                fields.get("themes", ""), age if age.casefold().endswith(" age") else ""
            ),
            archive_format="Limited Series"
            if fields.get("format", "").casefold() == "limited series"
            else None,
        ),
    )
