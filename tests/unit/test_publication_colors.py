import pytest

from pullbox.core.comicinfo_text import ColorFlag
from pullbox.core.publication_colors import (
    PublicationColor,
    comicinfo_flag,
    interior_color,
    series_color_hints,
)


@pytest.mark.parametrize(
    ("palette", "flag"),
    [
        ("full_color", "No"),
        ("two_color", "No"),
        ("mixed", "No"),
        ("black_and_white", "Yes"),
        ("grayscale", "Yes"),
        ("unknown", "Unknown"),
        ("not_black_and_white", "No"),
    ],
)
def test_color_flag_does_not_discard_specific_palette(palette, flag):
    assert comicinfo_flag(palette) == flag
    assert interior_color(PublicationColor(palette), ColorFlag(flag)) == palette


def test_conflicting_legacy_flags_do_not_resurrect_a_stale_palette():
    assert comicinfo_flag(None) is None
    assert interior_color(PublicationColor.FULL, ColorFlag.YES) == PublicationColor.BLACK_AND_WHITE
    assert interior_color(PublicationColor.GRAYSCALE, None) is None


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        (
            "Color Cover; Black and White Interior",
            {"cover_color": "Full Color", "interior_color": "Black and White"},
        ),
        (
            "colour cover with greyscale interiors",
            {"cover_color": "Full Color", "interior_color": "Grayscale"},
        ),
        ("four color", {"interior_color": "Full Color"}),
        ("B&W", {"interior_color": "Black and White"}),
        ("two-colour cover", {"cover_color": "Two-Color"}),
        ("black and white with some color", {"interior_color": "Mixed"}),
        ("color cover; unknown interior stock", {"cover_color": "Full Color"}),
        ("color cover; grayscale cover", {}),
        ("color or black and white depending on printing", {}),
        (None, {}),
    ],
)
def test_series_color_is_only_a_scoped_hint(description, expected):
    assert series_color_hints(description) == expected
