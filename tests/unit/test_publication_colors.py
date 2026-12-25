import pytest

from pullbox.core.comicinfo_text import ColorFlag
from pullbox.core.publication_colors import (
    COLOR_OPTIONS,
    PublicationColor,
    comicinfo_flag,
    interior_color,
    series_color_defaults,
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
        ("color; varies by printing", {}),
        (
            "color cover; foil variant cover; black and white interiors",
            {"interior_color": "Black and White"},
        ),
        ("color cover; grayscale; unknown interiors", {"cover_color": "Full Color"}),
        ("color or black and white depending on printing", {}),
        (None, {}),
    ],
)
def test_series_color_is_a_scoped_default(description, expected):
    defaults = series_color_defaults(description)
    assert {key: COLOR_OPTIONS[key][value] for key, value in defaults.items()} == expected
