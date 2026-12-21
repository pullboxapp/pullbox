"""Conservative normalization of catalog labels, never filenames or story titles."""

import re

from pullbox.schemas.publication import PublicationFacts

_FORMATS = {
    "ongoing": "ongoing_series",
    "ongoing series": "ongoing_series",
    "was ongoing series": "ongoing_series",
    "limited": "limited_series",
    "limited series": "limited_series",
    "mini series": "limited_series",
    "miniseries": "limited_series",
    "one shot": "one_shot",
    "collected edition": "collected_edition",
    "collection": "collected_edition",
    "original graphic novel": "graphic_novel",
    "graphic novel": "graphic_novel",
    "gn": "graphic_novel",
    "ogn": "graphic_novel",
}
_TYPES = {
    "book": "book",
    "magazine": "magazine",
    "digital": "digital_only",
    "digital only": "digital_only",
}
_EDITIONS = {
    "omnibus": "omnibus",
    "compendium": "compendium",
    "deluxe": "deluxe",
    "deluxe edition": "deluxe",
    "absolute edition": "absolute",
    "library edition": "library",
    "collector's edition": "collectors",
    "collectors edition": "collectors",
    "original graphic novel": "original_graphic_novel",
    "ogn": "original_graphic_novel",
}
_BINDINGS = {
    "hc": "hardcover",
    "hardcover": "hardcover",
    "hard cover": "hardcover",
    "tp": "trade_paperback",
    "tpb": "trade_paperback",
    "trade paperback": "trade_paperback",
    "softcover": "softcover",
    "soft cover": "softcover",
    "paperback": "paperback",
}
_CONSTRUCTION = {
    "saddle stitched": "saddle_stitched",
    "perfect bound": "perfect_bound",
    "squarebound": "squarebound",
    "square bound": "squarebound",
    "case bound": "case_bound",
}
_WORDS = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]
_ORDINAL = re.compile(
    r"\b(vol(?:ume)?\.?|book|part) ([1-9][0-9]{0,5}|" + "|".join(_WORDS[1:]) + r")$"
)
_MATERIAL = re.compile(r"\b(?:" + "|".join(sorted(_BINDINGS, key=len, reverse=True)) + r")\b")
# Only peel complete trailing labels. "Absolute Superman" is not an Absolute Edition.
_SUFFIX = re.compile(
    r"(?:^|\s)("
    + "|".join(
        re.escape(k)
        for k in sorted(
            {*_BINDINGS, *_EDITIONS, "gn", "graphic novel", "annual", "one shot", "special"},
            key=len,
            reverse=True,
        )
    )
    + r")$"
)


def _clean(value: str | None) -> str:
    return " ".join(
        (value or "").casefold().replace("_", " ").replace("-", " ").replace("\u2019", "'").split()
    )


def comicvine_label(title: str | None) -> str | None:
    """Only explicit format labels or leading book ordinals, never story prose."""
    text = _clean(title)
    if _SUFFIX.fullmatch(text):
        return text
    prefix = text.partition(":")[0].strip()
    return prefix if _ORDINAL.fullmatch(prefix) and not prefix.startswith("part ") else None


def _tokens(title: str | None) -> tuple[list[str], str | None, int | None]:
    text = _clean(title)
    labels: list[str] = []
    ordinal = None
    number = None
    if re.search(r"\bannual(?: \d{4})? #\d+$", text):
        return ["annual"], None, None
    if "#" in text or "/" in text:
        return [], None, None
    for _ in range(6):
        if number is None and (match := _ORDINAL.search(text)):
            ordinal = "volume" if match[1].startswith("vol") else match[1]
            number = int(match[2]) if match[2].isdigit() else _WORDS.index(match[2])
        elif match := _SUFFIX.search(text):
            labels.append(match[1])
        else:
            break
        text = text[: match.start()].rstrip()
    return labels, ordinal, number


def binding_options(value: str | None) -> set[str]:
    return {_BINDINGS[key] for key in _MATERIAL.findall(_clean(value))}


def normalize(
    *,
    title: str | None = None,
    label: str | None = None,
    markers: tuple[str, ...] = (),
    publication: str | None = None,
    publishing: str | None = None,
    binding: str | None = None,
    construction: str | None = None,
) -> PublicationFacts:
    """Structured labels win over a catalog suffix. Ambiguous constructions stay unknown."""
    suffix, ordinal, number = _tokens(title)
    tags = [_clean(v) for v in (publishing, label, *markers) if v] + suffix
    editions = tuple(dict.fromkeys(_EDITIONS[k] for k in tags if k in _EDITIONS))
    form = next((_FORMATS[k] for k in tags if k in _FORMATS), None)
    if not form and ("omnibus" in editions or "compendium" in editions):
        form = "collected_edition"
    designation = next((k for k in tags if k in {"annual", "special", "regular"}), None)
    if not designation and ("regular issue" in tags or ("comic" in tags and "#" in (title or ""))):
        designation = "regular"
    physical = _clean(binding)
    build = _clean(construction)
    # A slash often describes two separate releases, not a selected printing.
    materials = binding_options(physical)
    cover = next((_BINDINGS[k] for k in tags if k in _BINDINGS), None)
    if materials:
        cover = next(iter(materials)) if len(materials) == 1 else None
    technique = next(
        (
            v
            for k, v in _CONSTRUCTION.items()
            if k in {build, *tags} or re.search(rf"\b{k}\b", physical)
        ),
        None,
    )
    kind = _TYPES.get(_clean(publication)) or next((_TYPES[k] for k in tags if k in _TYPES), None)
    if not kind and (cover or form in {"graphic_novel", "collected_edition"}):
        kind = "book"
    return PublicationFacts(
        publication_type=kind,
        publishing_format=form,
        issue_designation=designation,
        edition_types=editions,
        binding=cover,
        construction=technique,
        volume_designation=ordinal,
        volume_number=number,
    )
