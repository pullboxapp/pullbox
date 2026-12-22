"""Keep original XML and older snapshots readable; normalize at the boundaries."""

from collections import Counter
from decimal import Decimal
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from pullbox.core.cover_prices import DEFAULT_MARKET, EURO_MARKETS, MARKET_CURRENCY, currency_amount
from pullbox.core.metroninfo import MAX_METRONINFO_FIELD_LENGTH


class IssuePriceEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    country: str | None = Field(
        default=None, min_length=2, max_length=2, pattern=r"^[A-Z]{2}$", strict=True
    )
    currency: str | None = Field(
        default=None, pattern=r"^[A-Z]{3}$", strict=True, exclude_if=lambda v: v is None
    )
    amount: str = Field(
        min_length=1,
        max_length=MAX_METRONINFO_FIELD_LENGTH,
        pattern=r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)$",
        strict=True,
    )

    @model_validator(mode="after")
    def require_context(self) -> Self:
        if not self.country and not self.currency:
            raise ValueError("Enter a country or currency for each cover price.")
        return self

    def normalized(self) -> Self:
        currency = self.currency or MARKET_CURRENCY.get(self.country or "")
        if not currency:
            return self
        country = self.country or DEFAULT_MARKET.get(currency)
        if country and MARKET_CURRENCY.get(country, currency) != currency:
            raise ValueError("The country and currency disagree.")
        if currency == "EUR" and country and country not in EURO_MARKETS:
            raise ValueError("Expected a euro market.")
        return type(self)(
            country=country, currency=currency, amount=currency_amount(self.amount, currency)
        )

    def label(self) -> str:
        try:
            entry = self.normalized()
        except ValueError:
            entry = self
        if entry.currency and DEFAULT_MARKET.get(entry.currency) == entry.country:
            return f"{entry.amount} {entry.currency}"
        return " ".join(s for s in (entry.country, entry.amount, entry.currency) if s)

    def xml_price(self) -> Self:
        entry = self.normalized()
        if not entry.country:
            raise ValueError("MetronInfo requires a country for every price.")
        return entry.model_copy(update={"currency": None})


type IssuePriceList = Annotated[tuple[IssuePriceEntry, ...], Field(min_length=1, max_length=128)]
PRICE_LIST: TypeAdapter[tuple[IssuePriceEntry, ...]] = TypeAdapter(IssuePriceList)


def parse_cover_prices(text: str) -> tuple[IssuePriceEntry, ...]:
    rows = []
    for line in text.strip().splitlines():
        parts = line.split()
        country = (
            parts.pop(0).upper() if parts and len(parts[0]) == 2 and parts[0].isalpha() else None
        )
        if len(parts) not in (1, 2):
            raise ValueError("Expected a cover price")
        if len(parts) == 2 and len(parts[0]) == 3 and parts[0].isalpha():
            parts.reverse()
        rows.append(
            IssuePriceEntry(
                country=country,
                amount=parts[0],
                currency=parts[1].upper() if len(parts) == 2 else None,
            ).normalized()
        )
    return PRICE_LIST.validate_python(rows)


def xml_price_keys(rows: tuple[IssuePriceEntry, ...]) -> Counter[tuple[str | None, Decimal]]:
    """Compare projected prices by market and exact amount, retaining duplicate counts."""
    return Counter((p.country, Decimal(p.amount)) for p in rows)


def xml_prices_match(
    embedded: tuple[IssuePriceEntry, ...] | str | None,
    projected: tuple[IssuePriceEntry, ...] | None,
) -> bool:
    return not isinstance(embedded, str) and xml_price_keys(embedded or ()) == xml_price_keys(
        projected or ()
    )


def with_markets(
    prices: tuple[IssuePriceEntry, ...], existing: tuple[IssuePriceEntry, ...] = ()
) -> tuple[IssuePriceEntry, ...]:
    """An explicit euro price can reuse a unique matching market, never invent one."""
    result = []
    for price in prices:
        row = price.normalized()
        if row.currency == "EUR" and not row.country:
            markets = {
                old.country
                for old in existing
                if old.country in EURO_MARKETS
                and old.currency in {None, "EUR"}
                and Decimal(old.amount) == Decimal(row.amount)
            }
            if len(markets) == 1:
                row = row.model_copy(update={"country": markets.pop()})
        result.append(row)
    return tuple(result)


def project_prices(
    prices: tuple[IssuePriceEntry, ...], embedded: tuple[IssuePriceEntry, ...] | str | None
) -> tuple[IssuePriceEntry, ...]:
    existing = embedded if isinstance(embedded, tuple) else ()
    return tuple(p.xml_price() for p in with_markets(prices, existing))


def equivalent_prices(
    left: tuple[IssuePriceEntry, ...], right: tuple[IssuePriceEntry, ...]
) -> bool:
    """Compare library or provider values without losing currency or repeated rows."""
    try:
        a = with_markets(left, right)
        b = with_markets(right, left)
    except ValueError:
        return False
    return Counter((p.country, p.currency, Decimal(p.amount)) for p in a) == Counter(
        (p.country, p.currency, Decimal(p.amount)) for p in b
    )
