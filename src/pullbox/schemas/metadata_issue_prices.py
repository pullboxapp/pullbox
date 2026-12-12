"""Ordered cover prices. Keep decimal spelling; a country is not a currency."""

from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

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

    def label(self) -> str:
        return " ".join(s for s in (self.country, self.amount, self.currency) if s)

    def xml_price(self) -> Self:
        if not self.country:
            raise ValueError("MetronInfo requires a country for every price.")
        return self.model_copy(update={"currency": None})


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
        rows.append(
            IssuePriceEntry(
                country=country,
                amount=parts[0],
                currency=parts[1].upper() if len(parts) == 2 else None,
            )
        )
    return PRICE_LIST.validate_python(rows)
