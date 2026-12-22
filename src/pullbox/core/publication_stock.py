"""Issue cover treatments and interior paper, with scoped legacy series hints."""

import re

_COMMON = ("Glossy", "Matte", "Newsprint", "Coated", "Uncoated", "Unknown")
_COVER = (
    "Cardstock",
    "Glossy Cardstock",
    "Matte Cardstock",
    "Foil",
    "Silver Foil",
    "Gold Foil",
    "Embossed",
    "Lenticular",
    "Die-Cut",
    "Gatefold",
    "Wraparound",
)
_PAPER = (
    "Bond",
    "Offset",
    "Baxter",
    "Mando",
    "Smooth White",
    "White Matte",
    "Thick Paper",
    "Lightweight Coated",
    "Pisa Brite",
)
# These two existing text fields store the label itself, not an enum code.
STOCK_OPTIONS = {
    "cover_type": {label: label for label in sorted(_COMMON + _COVER)},
    "paper_stock": {label: label for label in sorted(_COMMON + _PAPER)},
}


def _clean(text: str) -> str:
    return " ".join(text.casefold().replace("-", " ").split()).rstrip(".")


_COVERS = {
    **{_clean(label): label for label in STOCK_OPTIONS["cover_type"]},
    "cardstock glossy": "Glossy Cardstock",
    "cardstock matte": "Matte Cardstock",
    "wrap around": "Wraparound",
}
_PAPERS = {
    **{_clean(label): label for label in STOCK_OPTIONS["paper_stock"]},
    "lwc": "Lightweight Coated",
    "glanzpapier": "Glossy",
    "mattes papier": "Matte",
    "papier glacé": "Glossy",
    "papier épais": "Thick Paper",
    "krantenpapier": "Newsprint",
    "glanzende": "Glossy",
    "couchê": "Coated",
}


def stock_choice(field: str, text: str) -> str | None:
    """Match whole stock labels only; a binding or variant name is not a finish."""
    name = _clean(text)
    if field == "cover_type":
        name = re.sub(r" covers?$", "", name).replace("card stock", "cardstock")
        return _COVERS.get(name)
    if field == "paper_stock":
        name = re.sub(r" interiors?$", "", name)
        return _PAPERS.get(name) or _PAPERS.get(name.removesuffix(" paper"))
    return None


def series_stock_hints(description: str | None) -> dict[str, str]:
    """An unqualified stock is interior evidence only, never an issue default."""
    candidates: dict[str, set[str]] = {"cover_type": set(), "paper_stock": set()}
    for raw in re.split("[;,]", description or ""):
        part = _clean(raw)
        # GCD sometimes includes an English translation in square brackets.
        if translation := re.fullmatch(r".+ \[([^\[\]]+)\]", part):
            part = translation[1]
        if part in {"kartonnen kaft", "capa cartonada"}:
            part = "cardstock cover"
        part = part.removeprefix("miolo ").removesuffix(" binnenpagina's")
        both = re.fullmatch(r"(.+?) covers? (?:and|&) interiors?", part)
        if both:
            part = both[1]
        field = "cover_type" if re.search(r" covers?$", part) else "paper_stock"
        for key in candidates if both else (field,):
            if (label := stock_choice(key, part)) and label != "Unknown":
                candidates[key].add(label)
    return {key: next(iter(labels)) for key, labels in candidates.items() if len(labels) == 1}
