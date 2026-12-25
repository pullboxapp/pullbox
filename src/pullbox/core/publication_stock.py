"""Issue cover treatments and interior paper, with scoped series defaults."""

import re

from pullbox.core.publication_scopes import scoped_defaults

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


def series_stock_defaults(description: str | None) -> dict[str, str]:
    """An unqualified stock describes the interior only."""
    parts = []
    for raw in re.split("[;,]", description or ""):
        part = _clean(raw)
        # GCD includes English translations in brackets. Don't discard a
        # conflicting finish or a restriction to a particular variant.
        if translation := re.fullmatch(r"([^\[\]]+) \[([^\[\]]+)\]", part):
            original, translated = translation.groups()
            field = "cover_type" if re.search(r" covers?$", original) else "paper_stock"
            label = stock_choice(field, original)
            if label:
                if label == stock_choice(field, translated):
                    part = original
            elif not re.search(
                r"\b(?:variants?|printings?|issues?|editions?|covers?|interiors?)\b|#", original
            ):
                part = translated
        if part in {"kartonnen kaft", "capa cartonada"}:
            part = "cardstock cover"
        parts.append(part.removeprefix("miolo ").removesuffix(" binnenpagina's"))
    return scoped_defaults(parts, "cover_type", "paper_stock", stock_choice)
