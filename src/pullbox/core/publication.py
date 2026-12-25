"""Conservative normalization of catalog labels, never filenames or story titles."""

import re

from pullbox.core.publication_dimensions import US_COMIC_SIZES, named_size
from pullbox.schemas.publication import PublicationFacts

_FORMATS = {
    "ongoing": "ongoing_series",
    "was ongoing": "ongoing_series",
    "was on going series": "ongoing_series",
    "ongoing series": "ongoing_series",
    "was ongoing series": "ongoing_series",
    "doorlopend": "ongoing_series",
    "was doorlopend": "ongoing_series",
    "série contínua (encerrada)": "ongoing_series",
    "fue una serie en curso": "ongoing_series",
    "fue una serie continua": "ongoing_series",
    "var pågående": "ongoing_series",
    "limited": "limited_series",
    "limited series": "limited_series",
    "mini series": "limited_series",
    "miniseries": "limited_series",
    "minissérie": "limited_series",
    "serie limitada": "limited_series",
    "one shot": "one_shot",
    "eenmalig": "one_shot",
    "éénmalig": "one_shot",
    "eénmalig": "one_shot",
    "engångspublikation": "one_shot",
    "edição única": "one_shot",
    "número único": "one_shot",
}
_TYPES = {
    "single issue": "single_issue",
    "regular issue": "single_issue",
    "comic book": "single_issue",
    "collected edition": "collected_edition",
    "collected editions": "collected_edition",
    "collection": "collected_edition",
    "comic strip collection": "collected_edition",
    "manga reprint collection": "collected_edition",
    "encadernado": "collected_edition",
    "verzamelbundel": "collected_edition",
    "original graphic novel": "graphic_novel",
    "graphic novel": "graphic_novel",
    "gn": "graphic_novel",
    "ogn": "graphic_novel",
    "album": "album",
    "anthology": "anthology",
    "mini comic": "mini_comic",
    "minicomic": "mini_comic",
    "ashcan": "ashcan",
    "ashcan edition": "ashcan",
    "magazine": "magazine",
}
_DESIGNATIONS = {
    "regular": "regular",
    "regular issue": "regular",
    "annual": "annual",
    "annual issue": "annual",
    "special": "special",
    "special issue": "special",
}
_DISTRIBUTION = {
    "print": "print",
    "digital": "digital_only",
    "digital only": "digital_only",
    "giveaway": "giveaway",
    "promotional": "promotional",
}
_EDITIONS = {
    "standard edition": "standard",
    "anniversary edition": "anniversary",
    "treasury edition": "treasury",
    "facsimile edition": "facsimile",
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
    "hardback": "hardcover",
    "hardbound": "hardcover",
    "harde kaft": "hardcover",
    "capa dura": "hardcover",
    "tapa dura": "hardcover",
    "tp": "trade_paperback",
    "tpb": "trade_paperback",
    "trade paperback": "trade_paperback",
    "sc": "softcover",
    "softcover": "softcover",
    "soft cover": "softcover",
    "tapa blanda": "softcover",
    "mass market paperback": "mass_market_paperback",
    "paperback": "paperback",
}
_CONSTRUCTION = {
    "saddle stitched": "saddle_stitched",
    "geheftet": "saddle_stitched",
    "ruggeniet": "saddle_stitched",
    "lombada com grampos": "saddle_stitched",
    "perfect bound": "perfect_bound",
    "squarebound": "squarebound",
    "square bound": "squarebound",
    "lombada quadrada": "squarebound",
    "dorso quadro": "squarebound",
    "case bound": "case_bound",
    "sewn": "sewn",
    "folded": "folded",
    "glued": "glued",
    "gelijmd": "glued",
    "limt rygg": "glued",
    "limmad": "glued",
}
# The original binding label may describe both material and construction.
# Keep it as evidence, not as the storage slot for either individual edit.
PUBLICATION_FIELDS = {
    "distribution": "distribution",
    "volume_designation": "volume_designation",
    "volume_number": "volume_number",
    "publication_type": "publication_type",
    "issue_designation": "issue_designation",
    "publishing_format": "publishing_format",
    "publication_edition": "edition_types",
    "publication_binding": "binding",
    "construction": "construction",
}


def publication_label(value: str) -> str:
    return {
        "one_shot": "One-Shot",
        "mini_comic": "Mini-Comic",
        "collectors": "Collector's",
        "saddle_stitched": "Saddle-Stitched",
    }.get(value, value.replace("_", " ").title())


PUBLICATION_OPTIONS = {
    key: {code: publication_label(code) for code in sorted(set(labels.values()))}
    for key, labels in (
        ("publication_type", _TYPES),
        ("publishing_format", _FORMATS),
        ("distribution", _DISTRIBUTION),
        ("publication_edition", _EDITIONS),
        ("publication_binding", _BINDINGS),
        ("construction", _CONSTRUCTION),
    )
}


VOLUME_PAIR = ("volume_designation", "volume_number")
PUBLICATION_OPTIONS["issue_designation"] = {
    key: publication_label(key) for key in _DESIGNATIONS.values()
}
PUBLICATION_OPTIONS["volume_designation"] = {
    key: publication_label(key) for key in ("volume", "book", "part")
}

# The run can supply evidence for individual books, but only the issue editor
# offers corrections to those physical facts.
ISSUE_PUBLICATION_OPTIONS = {
    key: choices for key, choices in PUBLICATION_OPTIONS.items() if key != "publishing_format"
}
INHERITABLE_PUBLICATION_FIELDS = frozenset(ISSUE_PUBLICATION_OPTIONS) - {"volume_designation"}
PHYSICAL_LABELS = ("dimensions", "paper_stock")

_MINI_SERIES = re.compile(r"\d{1,3} issue (?:mini ?series|limited series)")
_TECHNIQUE = re.compile(r"\b(?:" + "|".join(_CONSTRUCTION) + r")\b")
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
            {
                *_BINDINGS,
                *_EDITIONS,
                "gn",
                "graphic novel",
                "annual",
                "one shot",
                "special",
                "collected edition",
                "ashcan edition",
            },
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
    if _SUFFIX.fullmatch(text) or text in _DESIGNATIONS:
        return text
    prefix = text.partition(":")[0].strip()
    return prefix if _ORDINAL.fullmatch(prefix) and not prefix.startswith("part ") else None


def _tokens(title: str | None) -> tuple[list[str], str | None, int | None]:
    text = _clean(title)
    if text in _DESIGNATIONS:
        return [text], None, None
    labels: list[str] = []
    ordinal = None
    number = None
    if match := re.search(r"\b(annual|special)(?: \d{4})? #\d+$", text):
        return [match[1]], None, None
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
    text = _clean(value)
    materials = {_BINDINGS[key] for key in _MATERIAL.findall(text)}
    # A generic cover description can qualify a more specific paperback label.
    if not re.search(r"/|\bor\b", text) and materials & {
        "trade_paperback",
        "mass_market_paperback",
    }:
        materials -= {"softcover", "paperback"}
    return materials


def _labels(value: str | None) -> list[str]:
    """Recognize whole catalog labels, including GCD's bracketed translations."""
    labels = []
    for text in _clean(value).split(";"):
        part = text.strip()
        if not part:
            continue
        if match := re.fullmatch(r".* \[([^\[\]]+)\]", part):
            part = match[1]
        if _MINI_SERIES.fullmatch(part):
            labels.append("limited series")
        elif part in {"promotional one shot", "one shot giveaway"}:
            labels.extend(
                ("one shot", "promotional" if part.startswith("promotional") else "giveaway")
            )
        elif part in {"one shot collected edition", "collected edition one shot"}:
            labels.extend(("one shot", "collected edition"))
        else:
            labels.append(part)
    return labels


def _publication_type(
    tags: list[str],
    publication: str,
    dimensions: str,
    editions: tuple[str, ...],
    designation: str | None,
    binding: str | None,
) -> str | None:
    if kind := next((_TYPES[key] for key in tags if key in _TYPES), None):
        return kind
    if "omnibus" in editions or "compendium" in editions:
        return "collected_edition"
    if publication == "magazine":
        # GCD uses "magazine" for comics too. A mixed or missing size isn't proof.
        if dimensions in {"magazine size", "standard magazine size"}:
            return "magazine"
        if not binding and named_size(dimensions) in US_COMIC_SIZES:
            return "single_issue"
        return None
    if publication in _TYPES:
        return _TYPES[publication]
    if not binding and "comic" in tags and designation:
        return "single_issue"
    return None


def normalize(
    *,
    title: str | None = None,
    label: str | None = None,
    markers: tuple[str, ...] = (),
    publication: str | None = None,
    publishing: str | None = None,
    binding: str | None = None,
    construction: str | None = None,
    dimensions: str | None = None,
) -> PublicationFacts:
    """Structured labels win over a catalog suffix. Ambiguous constructions stay unknown."""
    suffix, ordinal, number = _tokens(title)
    tags = [tag for v in (publishing, label, *markers) for tag in _labels(v)] + suffix
    editions = tuple(dict.fromkeys(_EDITIONS[k] for k in tags if k in _EDITIONS))
    distribution = tuple(
        dict.fromkeys(_DISTRIBUTION[k] for k in [*tags, _clean(publication)] if k in _DISTRIBUTION)
    )
    form = next((_FORMATS[k] for k in tags if k in _FORMATS), None)
    designation = next((_DESIGNATIONS[k] for k in tags if k in _DESIGNATIONS), None)
    physical = _clean(binding)
    materials = (
        binding_options(physical)
        or binding_options(label)
        or binding_options(" ".join(k for k in tags if k in _BINDINGS))
    )
    cover = next(iter(materials)) if len(materials) == 1 else None
    if (
        not designation
        and "comic" in tags
        and re.search(r"#\d+$", title or "")
        and not cover
        and not editions
        and form != "one_shot"
    ):
        designation = "regular"
    builds = {_CONSTRUCTION[k] for k in _TECHNIQUE.findall(physical)}
    builds.update(_CONSTRUCTION[k] for k in [*tags, _clean(construction)] if k in _CONSTRUCTION)
    technique = next(iter(builds)) if len(builds) == 1 else None
    kind = _publication_type(
        tags, _clean(publication), _clean(dimensions), editions, designation, cover
    )
    return PublicationFacts(
        publication_type=kind,
        publishing_format=form,
        issue_designation=designation,
        edition_types=editions,
        distribution=distribution,
        binding=cover,
        construction=technique,
        volume_designation=ordinal,
        volume_number=number,
    )


def publication_choice(facts: PublicationFacts, field: str) -> str | None:
    if field == "distribution":
        return facts.distribution[0] if len(facts.distribution) == 1 else None
    if field == "volume_number":
        return str(facts.volume_number) if facts.volume_number else None
    if field == "publication_edition":
        # A single selection must not silently discard other edition labels.
        return facts.edition_types[0] if len(facts.edition_types) == 1 else None
    value = getattr(facts, PUBLICATION_FIELDS[field])
    return value if isinstance(value, str) else None


def publication_choices(*, issue: bool = False, **labels: str | None) -> dict[str, str]:
    facts = normalize(
        title=labels.get("title"),
        label=labels.get("label"),
        publication=labels.get("publication"),
        publishing=labels.get("publishing"),
        binding=labels.get("binding"),
        construction=labels.get("construction"),
        dimensions=labels.get("dimensions"),
    )
    return {
        field: value
        for field in PUBLICATION_FIELDS
        if (issue or field not in (*VOLUME_PAIR, "issue_designation"))
        and (value := publication_choice(facts, field))
    }


def legacy_publication(kind: str | None) -> PublicationFacts:
    """Editor fallback only. Never infer a tracking type from an editor value."""
    match kind:
        case "standard" | "issue":
            return PublicationFacts(publication_type="single_issue")
        case "gn" | "graphic_novel":
            return PublicationFacts(publication_type="graphic_novel")
        case "ogn":
            return PublicationFacts(
                publication_type="graphic_novel", edition_types=("original_graphic_novel",)
            )
        case "tpb":
            return PublicationFacts(publication_type="collected_edition", binding="trade_paperback")
        case "hc" | "hardcover":
            return PublicationFacts(binding="hardcover")
        case "omnibus" | "compendium":
            return PublicationFacts(publication_type="collected_edition", edition_types=(kind,))
        case "deluxe":
            return PublicationFacts(edition_types=("deluxe",))
        case "one_shot":
            return PublicationFacts(publishing_format="one_shot")
        case _:
            return PublicationFacts()
