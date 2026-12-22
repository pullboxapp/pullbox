"""A size label is not an exact measurement or a publication type."""

import pytest

from pullbox.core.publication_dimensions import NAMED_SIZES, normalize_dimensions
from pullbox.services.issue_metadata_editor import IssueMetadataEditError, custom_issue_value


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("standard Modern Age U.S.", "Standard Modern Age US"),
        ("Standard Silver Age U. S.", "Standard Silver Age US"),
        ("standard golden age us", "Standard Golden Age US"),
        ("standard magazine size", "Magazine"),
        ("digest size", "Digest"),
        ("albumformaat", "Album"),
        ("a5", "A5"),
        ('6 5/8" x 10 3/16"', "6 5/8 x 10 3/16 in"),
        ('7 1/4" by 11 1/4"', "7 1/4 x 11 1/4 in"),
        ('8.5 " x 10.75"', "8.5 x 10.75 in"),
        ("7.25 in. x 10.875 in.", "7.25 x 10.875 in"),
        ("6-5/8 x 10-3/16 inches", "6 5/8 x 10 3/16 in"),
        ("6\u215d\u2033 \u00d7 10\u00bc\u2033", "6 5/8 x 10 1/4 in"),
        ("6 \u215d x 10 \u00bc in", "6 5/8 x 10 1/4 in"),
        ("6 1/3 x 10 1/7 in", "6 1/3 x 10 1/7 in"),
        ("17,50cm X 26,500cm", "17.50 x 26.500 cm"),
        ("17 x 26cm", "17 x 26 cm"),
        ("170.12345678901234567890 mm x 260 mm", "170.12345678901234567890 x 260 mm"),
        ("6 in x 26 cm", "6 in x 26 cm"),
    ],
)
def test_size_normalization_preserves_measured_precision(raw, expected):
    assert normalize_dimensions(raw) == expected
    assert normalize_dimensions(expected) == expected
    assert custom_issue_value("dimensions", raw) == expected


def test_named_choices_do_not_imply_measurements():
    assert all(normalize_dimensions(name) == name for name in NAMED_SIZES)
    assert normalize_dimensions(None) is None


@pytest.mark.parametrize(
    "raw",
    [
        "6 x 10",
        "6 x 10 px",
        "0 x 8 in",
        "-6 x 9 in",
        "6 1/0 x 9 in",
        "6 x 10 x 1 cm",
        "6 in. approx. x 8 in.",
        "Standard Golden Age US (#1-5); digest (#6 onward)",
        "A4 (trimmed)",
        '6" x 9"\nfoo',
        "17 cm x",
        "17 x 26 cm or 18 x 29 cm",
        "1" * 250 + "x1in",
    ],
)
def test_no_guesses_for_unscoped_compound_or_malformed_sizes(raw):
    assert normalize_dimensions(raw) is None
    with pytest.raises(IssueMetadataEditError):
        custom_issue_value("dimensions", raw)
