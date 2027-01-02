"""Shared column definitions and sort directions for UI tables."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal, get_args

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

ColumnKind = Literal["text", "bytes", "count", "datetime", "rank"]
Alignment = Literal["left", "right"]
Direction = Literal["asc", "desc"]


@dataclass(frozen=True, slots=True)
class SortColumn[Binding]:
    """A table heading and its feature-owned binding, if sortable."""

    key: str
    label: str
    kind: ColumnKind = "text"
    align: Alignment = "left"
    first: Direction | None = None
    binding: Binding | None = None

    def __post_init__(self) -> None:
        if not self.key.isidentifier() or not self.label.strip():
            raise ValueError("A column needs a field identifier and a visible label")
        if self.kind not in get_args(ColumnKind) or self.align not in get_args(Alignment):
            raise ValueError(f"Invalid kind or alignment for {self.key}")
        if self.first is not None and self.first not in get_args(Direction):
            raise ValueError(f"Invalid first direction for {self.key}")
        if (self.first is None) != (self.binding is None):
            raise ValueError(f"Supply both first direction and binding for {self.key} or neither")

    def transition(self, applied: str | None) -> tuple[str | None, str | None]:
        """Return the applied order and the next signed field."""
        if self.first is None:
            return None, None
        descending = f"-{self.key}"
        if applied == descending:
            return "descending", self.key
        if applied == self.key:
            return "ascending", descending
        return None, descending if self.first == "desc" else self.key


def normalize_sort[Binding, Default: str | None](
    columns: Sequence[SortColumn[Binding]],
    raw: str | None,
    *,
    default: Default,
    allow_repeated_minus: bool = True,
) -> str | Default:
    """Resolve a signed UI field, with None as an explicit relevance default."""
    if len({column.key for column in columns}) != len(columns):
        raise ValueError("Duplicate table column key")
    allowed = {column.key for column in columns if column.first is not None}
    if default is not None and default.removeprefix("-") not in allowed:
        raise ValueError(f"Invalid default sort: {default}")
    if not raw:
        return default
    # Library and History both accept repeated leading minus signs in existing links.
    field = raw.lstrip("-") if allow_repeated_minus else raw.removeprefix("-")
    if field not in allowed:
        return default
    return f"-{field}" if raw.startswith("-") else field


def sort_binding[Binding](columns: Sequence[SortColumn[Binding]], applied: str) -> Binding:
    """Resolve a normalized order to the column's trusted execution binding."""
    field = applied.removeprefix("-")
    binding = next((column.binding for column in columns if column.key == field), None)
    if binding is None:
        raise ValueError(f"Cannot order rows by {field}")
    return binding


type RowBinding[Row] = Callable[[Row], str | int | datetime | None]


def order_rows[Row](
    rows: Sequence[Row],
    columns: Sequence[SortColumn[RowBinding[Row]]],
    applied: str,
    *,
    group: Callable[[Row], int],
) -> list[Row]:
    """Order a complete snapshot. The incoming order breaks ties within each group."""
    binding = sort_binding(columns, applied)
    present = []
    missing = []
    for row in rows:
        value = binding(row)
        if value is None:
            missing.append(row)
        else:
            present.append((value, row))

    # Only the primary value reverses. Stable sorting keeps missing values last
    # within each group and preserves the caller's tie order in both directions.
    present.sort(key=lambda pair: pair[0], reverse=applied.startswith("-"))
    ordered = [row for _, row in present] + missing
    ordered.sort(key=group)
    return ordered
