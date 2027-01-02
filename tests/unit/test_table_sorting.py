"""Direction and field validation for shared sortable columns."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from pullbox.ui.table_sorting import RowBinding, SortColumn, normalize_sort, order_rows

NAME = SortColumn("name", "Name", first="asc", binding="name")
SIZE = SortColumn("size", "Size", kind="bytes", align="right", first="desc", binding="size")
FIXED = SortColumn[str]("quality", "Quality")
COLUMNS = (NAME, SIZE, FIXED)


def test_size_offers_largest_first_then_reverses_the_applied_order() -> None:
    assert SIZE.transition("name") == (None, "-size")
    assert SIZE.transition("-size") == ("descending", "size")
    assert SIZE.transition("size") == ("ascending", "-size")
    assert SIZE.transition(None) == (None, "-size")


def test_text_starts_ascending_and_fixed_headings_never_offer_a_sort() -> None:
    assert NAME.transition("-size") == (None, "name")
    assert NAME.transition("name") == ("ascending", "-name")
    assert FIXED.transition("quality") == (None, None)
    assert FIXED.transition("-size") == (None, None)


@pytest.mark.parametrize("raw", [None, "", " ", "-size ", " size", "updated_at", "-quality", "-"])
def test_only_sortable_fields_on_this_table_can_override_the_default(raw: str | None) -> None:
    assert normalize_sort(COLUMNS, raw, default="name") == "name"
    assert normalize_sort(COLUMNS, raw, default="-size") == "-size"
    assert normalize_sort(COLUMNS, raw, default=None) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("name", "name"),
        ("-name", "-name"),
        ("size", "size"),
        ("-size", "-size"),
        ("--size", "-size"),
    ],
)
def test_preserves_existing_server_sort_links(raw: str, expected: str) -> None:
    assert normalize_sort(COLUMNS, raw, default=None) == expected


@pytest.mark.parametrize(
    ("raw", "expected"), [("size", "size"), ("-size", "-size"), ("--size", "-completed_at")]
)
def test_single_minus_tables_keep_their_existing_fallback(raw: str, expected: str) -> None:
    completed = SortColumn("completed_at", "Completed", first="desc", binding="completed_at")
    assert (
        normalize_sort((SIZE, completed), raw, default="-completed_at", allow_repeated_minus=False)
        == expected
    )


@pytest.mark.parametrize("default", ["", "updated_at", "-quality", "--size"])
def test_default_must_be_canonical_and_sortable(default: str) -> None:
    with pytest.raises(ValueError, match="default"):
        normalize_sort(COLUMNS, "size", default=default)


def test_keys_are_unique_even_for_fixed_headings() -> None:
    with pytest.raises(ValueError, match="Duplicate"):
        normalize_sort((*COLUMNS, SortColumn("size", "Other")), None, default=None)


@pytest.mark.parametrize(
    "invalid",
    [
        {"key": ""},
        {"key": "-size"},
        {"key": "size "},
        {"label": " "},
        {"first": "asc"},
        {"binding": "size"},
        {"first": "down", "binding": "size"},
        {"align": "diagonal"},
        {"kind": "html"},
    ],
)
def test_invalid_column_definitions_fail_early(invalid: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        SortColumn(**{"key": "size", "label": "Size", **invalid})


@pytest.mark.parametrize(
    ("values", "descending", "ascending"),
    [
        ({"A": 1536, "B": 0, "C": None, "D": 1536, "E": 512}, "ADEBC", "BEADC"),
        ({"A": 1536, "B": 0, "C": None, "D": 1535, "E": None}, "ADBCE", "BDACE"),
    ],
)
def test_snapshot_order_uses_raw_bytes_and_keeps_missing_values_last(
    values: dict[str, int | None], descending: str, ascending: str
) -> None:
    columns: tuple[SortColumn[RowBinding[str]], ...] = (
        SortColumn("size", "Size", kind="bytes", first="desc", binding=values.__getitem__),
    )
    keys = list(values)
    assert order_rows(keys, columns, "-size", group=lambda _: 0) == list(descending)
    assert order_rows(keys, columns, "size", group=lambda _: 0) == list(ascending)
    assert keys == list(values)


def test_snapshot_order_preserves_text_and_instant_ties_across_groups() -> None:
    instant = datetime(2027, 1, 1, tzinfo=UTC)
    values = {
        "zebra": instant - timedelta(days=1),
        "Alpha": instant,
        "alpha": instant.astimezone(timezone(timedelta(hours=-8))),
        "beta": None,
        "folder": None,
    }
    columns: tuple[SortColumn[RowBinding[str]], ...] = (
        SortColumn("name", "Name", first="asc", binding=str.lower),
        SortColumn(
            "modified", "Modified", kind="datetime", first="desc", binding=values.__getitem__
        ),
        SortColumn("quality", "Quality"),
    )

    def ordered(applied: str) -> list[str]:
        return order_rows(list(values), columns, applied, group=lambda key: int(key != "folder"))

    assert ordered("name") == ["folder", "Alpha", "alpha", "beta", "zebra"]
    assert ordered("-modified") == ["folder", "Alpha", "alpha", "zebra", "beta"]
    assert ordered("modified") == ["folder", "zebra", "Alpha", "alpha", "beta"]
    for invalid in ("quality", "-missing"):
        with pytest.raises(ValueError, match="Cannot order"):
            ordered(invalid)
