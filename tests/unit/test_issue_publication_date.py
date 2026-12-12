"""Library date precision must not depend on a locale or an invented first day."""

import pytest

from pullbox.services.issue_metadata_editor import IssueMetadataEditError, custom_issue_value


@pytest.mark.parametrize(
    "label,iso,precision,uncertain",
    [
        ("2009", "2009", "year", False),
        ("2009-12", "2009-12", "month", False),
        ("2008-02-29", "2008-02-29", "day", False),
        ("December 2009", "2009-12", "month", False),
        ("Dec. 2009?", "2009-12", "month", True),
        ("December 1, 2009", "2009-12-01", "day", False),
        ("1 December 2009", "2009-12-01", "day", False),
        ("Winter 2009", None, "text", False),
        ("November/December 2009", None, "text", False),
    ],
)
def test_publication_date_retains_original_and_precision(label, iso, precision, uncertain):
    from pullbox.core.issue_publication_date import parse_publication_date

    assert custom_issue_value("publication_date", label) == label
    result = parse_publication_date(label)
    assert (result.iso, result.precision, result.uncertain) == (iso, precision, uncertain)


@pytest.mark.parametrize(
    "bad", ["0000", "2009-00", "2009-13", "2009-02-29", "2009-12-00", "2009\n", "?", "X" * 256]
)
def test_publication_date_rejects_invalid_dates_and_control_characters(bad):
    with pytest.raises(IssueMetadataEditError, match="publication date"):
        custom_issue_value("publication_date", bad)


@pytest.mark.parametrize(
    "format_name,month,day",
    [
        ("YYYY-MM-DD", "2009-12", "2009-12-01"),
        ("MMM DD, YYYY", "Dec 2009", "Dec 01, 2009"),
        ("MM/DD/YYYY", "12/2009", "12/01/2009"),
        ("DD/MM/YYYY", "12/2009", "01/12/2009"),
    ],
)
def test_publication_date_display_respects_known_parts(monkeypatch, format_name, month, day):
    from pullbox.core import display_time
    from pullbox.ui.formatters import format_publication_date

    monkeypatch.setattr(
        display_time, "get_cached_display_settings", lambda: {"date_format": format_name}
    )
    assert format_publication_date("December 2009") == month
    assert format_publication_date("2009-12-01") == day
    assert format_publication_date("2009?") == "2009?"
    assert format_publication_date("Winter 2009") == "Winter 2009"
