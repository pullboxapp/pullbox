"""Facts used only to verify an unnumbered collected edition before acquisition."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pullbox.core.metadata_identity import ExternalIdentityRef


def title_key(title: str) -> str:
    normalized = unicodedata.normalize("NFKC", title).casefold()
    return " ".join(re.sub(r"[:\u2013\u2014-]", " ", normalized).split())


class EditionConflictError(ValueError):
    """Known contrary evidence cannot be filled in by another catalog."""


@dataclass(frozen=True)
class EditionReading:
    title: str
    member_id: str | None
    isbn: str | None
    complete: bool
    cross_ids: tuple[ExternalIdentityRef, ...] = ()


def agrees(actual: object, expected: object) -> bool:
    if actual is None or actual == "":
        return False
    if actual != expected:
        raise EditionConflictError
    return True


def text_fact(value: object) -> str | None:
    return value.strip().casefold() if isinstance(value, str) and value.strip() else None


def isbn_fact(value: object) -> str | None:
    return value.strip() or None if isinstance(value, str) and len(value) <= 32 else None


@dataclass(frozen=True)
class GcdEditionSeries:
    publication: str | None
    binding: str | None
    member_count: int | None
    member_id: str | None


@dataclass(frozen=True)
class EditionPrinting:
    base_printing: bool | None
    first_volume: bool | None
    year: int | None
    isbn: str | None

    @classmethod
    def gcd(cls, row: dict[str, object]) -> EditionPrinting:
        date = str(row.get("key_date") or "")
        year = int(date[:4]) if re.match(r"^[1-9][0-9]{3}-", date) else None
        return cls(
            row.get("variant_of") is None and not row.get("variant_name")
            if "variant_of" in row
            else None,
            (
                row["volume"] in (None, "", "1")
                or (type(row["volume"]) is int and row["volume"] == 1)
            )
            if "volume" in row
            else None,
            year,
            isbn_fact(row.get("isbn")),
        )
