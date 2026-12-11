"""Metron arc page ordering, separate from the API's recorded response sequence."""

from collections.abc import Sequence
from datetime import date

from pullbox.schemas.metadata_sources import ProviderIssueRead, ProviderSeriesRead


def publication_issues(
    issues: Sequence[ProviderIssueRead], series: Sequence[ProviderSeriesRead]
) -> list[ProviderIssueRead]:
    names = {row.external_id: (row.sort_title or row.title).casefold() for row in series}
    # Metron's arc detail orders by cover date, store date, series sort name,
    # then its text issue number. Keep API order for exact ties; nulls sort last.
    return sorted(
        issues,
        key=lambda row: (
            row.cover_date is None,
            row.cover_date or date.max,
            row.store_date is None,
            row.store_date or date.max,
            names[row.series_external_id],
            row.issue_number_text.casefold(),
        ),
    )
