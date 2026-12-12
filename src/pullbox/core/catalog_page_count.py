"""Exact catalog counts that cannot be represented by an XML PageCount."""

import re

from pydantic import BaseModel, ConfigDict, Field


class CatalogPageCount(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    milli: int = Field(ge=0, le=1_000_000_000)
    uncertain: bool

    @property
    def number(self) -> str:
        whole, fraction = divmod(self.milli, 1000)
        return f"{whole}.{fraction:03d}".rstrip("0").rstrip(".")

    def __str__(self) -> str:
        return self.number + ("?" if self.uncertain else "")


def parse_catalog_pages(text: str) -> int | CatalogPageCount:
    match = re.fullmatch(r"([0-9]{1,7})(?:\.([0-9]{1,3}))?(\?)?", text)
    if not match:
        raise ValueError("Invalid catalog page count")
    whole, fraction, uncertain = match.groups()
    milli = int(whole) * 1000 + int((fraction or "").ljust(3, "0"))
    if milli > 1_000_000_000:
        raise ValueError("Catalog page count exceeds limit")
    if not uncertain and milli % 1000 == 0:
        return milli // 1000
    return CatalogPageCount(milli=milli, uncertain=bool(uncertain))


def gcd_catalog_pages(pages: object, uncertain: object) -> tuple[int | None, str | None]:
    """Only unambiguous whole pages are eligible for automatic enrichment."""
    if pages is None or uncertain not in (None, False, True):
        return None, None
    try:
        value = parse_catalog_pages(str(pages) + ("?" if uncertain else ""))
    except ValueError:
        return None, None
    if isinstance(value, int):
        return value, None
    return None, str(value)
