"""Cover treatments and interior stock are independent issue facts."""

import pytest

from pullbox.core.publication_stock import STOCK_OPTIONS, series_stock_defaults, stock_choice


@pytest.mark.parametrize(
    "raw,cover,interior",
    [
        ("glossy cover; matte paper interiors", "Glossy", "Matte"),
        ("Card Stock Glossy cover; Glossy interior", "Glossy Cardstock", "Glossy"),
        ("glossy cardstock covers, newsprint interiors", "Glossy Cardstock", "Newsprint"),
        ("cardstock cover", "Cardstock", None),
        ("Glossy Paper", None, "Glossy"),
        ("Bond", None, "Bond"),
        ("newsprint cover and interior", "Newsprint", "Newsprint"),
        ("kartonnen kaft; glanzende binnenpagina's", "Cardstock", "Glossy"),
        ("miolo offset; capa cartonada", "Cardstock", "Offset"),
        (
            "couverture cartonnée rigide [cardstock cover]; papier glacé [glossy interiors]",
            "Cardstock",
            "Glossy",
        ),
        ("cardstock cover; glossy interior; matte interior", "Cardstock", None),
        ("glossy cover; unknown paper", "Glossy", None),
        ("glossy; unknown interiors", None, None),
        ("glossy covers; matte interiors; varies by printing", None, None),
        ("glossy cover; foil variant cover; newsprint", None, "Newsprint"),
        ("glossy cover [matte cover]; newsprint", None, "Newsprint"),
        ("variant only [foil cover]; glossy interiors", None, "Glossy"),
        ("matte [glossy]", None, None),
        ("papier glacé [glossy interiors]", None, "Glossy"),
        ("Unknown", None, None),
        ("glossy or matte covers", None, None),
        ("Foil", None, None),
        ("Case Bound", None, None),
        (None, None, None),
    ],
)
def test_series_defaults_are_scoped_and_unambiguous(raw, cover, interior):
    assert series_stock_defaults(raw) == {
        field: value for field, value in (("cover_type", cover), ("paper_stock", interior)) if value
    }


def test_only_recognized_labels_become_stock_choices():
    for field, options in STOCK_OPTIONS.items():
        for value in options:
            assert stock_choice(field, value) == value
    assert stock_choice("cover_type", "Card Stock Cover") == "Cardstock"
    assert stock_choice("cover_type", "silver foil cover") == "Silver Foil"
    assert stock_choice("cover_type", "Case Bound") is None
    assert stock_choice("cover_type", "Foil variant by Alex") is None
    assert stock_choice("paper_stock", "glossy cover") is None
    assert stock_choice("paper_stock", "  matte   paper  ") == "Matte"
