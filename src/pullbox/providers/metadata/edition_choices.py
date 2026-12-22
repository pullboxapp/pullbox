"""Manual suggestions from a single issue detail, never from its alternate printings."""

from collections.abc import Mapping
from typing import Literal

from pullbox.core.issue_barcodes import barcode_gtin
from pullbox.schemas.metadata_issue_prices import parse_cover_prices
from pullbox.schemas.metadata_sources import EditionChoices


def _text(value: object, limit: int) -> str | None:
    if not isinstance(value, str) or len(value) > limit or not value.isprintable():
        return None
    return value.strip() or None


def _prices(value: str | None) -> str | None:
    # Never offer part of a multi-market price list.
    if not value or not all(part.strip() for part in value.split(";")):
        return None
    try:
        rows = parse_cover_prices(value.replace(";", "\n"))
    except ValueError:
        return None
    if any(not row.currency or row.amount.startswith("-") for row in rows):
        return None
    result = "\n".join(row.label() for row in rows)
    return result if len(result) <= 512 else None


def _choices(
    *, label: str | None, price: str | None, isbn: object, code: object, generic_barcode: bool
) -> EditionChoices | None:
    prices = _prices(price)
    book = _text(isbn, 40)
    isbn_gtin = barcode_gtin("isbn", book)
    literal = _text(code, 40)
    upc_gtin = barcode_gtin("upc", literal)
    generic = barcode_gtin("gtin", literal) if generic_barcode else None
    if generic and upc_gtin and generic != upc_gtin:
        # An untyped barcode can be both a full GTIN and a UPC with an add-on.
        generic = upc_gtin = None
    if not (prices or isbn_gtin or upc_gtin or generic):
        return None
    gtin = None
    derived: Literal["ISBN", "UPC"] | None = None
    if generic and not upc_gtin:
        gtin = generic
    elif upc_gtin and not isbn_gtin:
        gtin, derived = upc_gtin, "UPC"
    elif isbn_gtin and not upc_gtin:
        gtin, derived = isbn_gtin, "ISBN"
    return EditionChoices(
        label=label,
        prices=prices,
        isbn=book if isbn_gtin else None,
        upc=literal if upc_gtin else None,
        gtin=gtin,
        gtin_from=derived,
    )


def gcd_choices(row: Mapping[str, object]) -> EditionChoices | None:
    if row.get("variant_of") is not None or row.get("variant_of_id") is not None:
        return None
    label = _text(row.get("variant_name"), 120)
    choices = _choices(
        label=label,
        price=_text(row.get("price"), 512),
        isbn=None if row.get("no_isbn") else row.get("isbn"),
        code=None if row.get("no_barcode") else row.get("barcode"),
        generic_barcode=True,
    )
    if label and choices is None:
        return EditionChoices(label=label)
    return choices


def metron_choices(row: Mapping[str, object]) -> EditionChoices | None:
    amount = _text(row.get("price"), 40)
    currency = _text(row.get("price_currency"), 3)
    return _choices(
        label="Main listing" if row.get("variants") else None,
        price=f"{amount} {currency}" if amount and currency else None,
        isbn=row.get("isbn"),
        code=row.get("upc"),
        generic_barcode=False,
    )
