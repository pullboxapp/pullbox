"""Only exact, unambiguous issue schedules share a preset."""

import pytest

from pullbox.services.issue_metadata_editor import IssueMetadataEditError, custom_issue_value


@pytest.mark.parametrize(
    ("printed", "expected"),
    [
        ("monthly", "Monthly"),
        ("ONCE  A MONTH", "Monthly"),
        ("Every two months", "Every other month"),
        ("every 2 weeks", "Every two weeks"),
        ("fortnightly", "Every two weeks"),
        ("semi-monthly", "Twice a month"),
        ("twice weekly", "Twice a week"),
        ("once a week", "Weekly"),
        ("every three months", "Quarterly"),
        ("Semiannual", "Twice a year"),
        ("yearly", "Annual"),
        ("one shot", "One-shot"),
    ],
)
def test_only_equivalent_schedules_share_a_preset(printed, expected):
    assert custom_issue_value("publication_frequency", printed) == expected


@pytest.mark.parametrize(
    "printed",
    [
        "bi-weekly",
        "Bimonthly",
        "12 times a year",
        "monthly except semi-monthly in July and August",
        "Monthly except in March",
        "Ten  issues a year",
        "Mensuel sauf en juillet",
        "x" * 255,
    ],
)
def test_preserve_exceptions_and_ambiguous_wording(printed):
    assert custom_issue_value("publication_frequency", printed) == printed


@pytest.mark.parametrize("printed", ["", "x" * 256, "once\na month", "monthly\t"])
def test_only_bounded_printable_wording_is_accepted(printed):
    with pytest.raises(IssueMetadataEditError, match="publication frequency"):
        custom_issue_value("publication_frequency", printed)
