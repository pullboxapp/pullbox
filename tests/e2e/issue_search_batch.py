"""Render the production Issue Search partial without starting external source I/O."""

from pullbox.ui.issue_search import ReleaseRow, release_row
from pullbox.ui.series_detail_routes import _templates


def batch_html(*rows: ReleaseRow, dc: bool = False) -> str:
    return (
        _templates()
        .get_template("partials/issue_search_results.html")
        .render(rows=rows, failures=(), search_log_id=1, partial=False, dc=dc, search_time_ms=5)
    )


def release(
    *,
    issue_id: int = 1,
    series_id: int = 1,
    owned: bool = False,
    rejected: bool = False,
    source: str = "First",
    title: str = "Batman 001.cbz",
    size: int = 512,
    direct_attempt_id: int | None = None,
) -> ReleaseRow:
    return release_row(
        {
            "title": title,
            "indexer_name": source,
            "indexer_id": 11,
            "download_url": f"https://example.invalid/{source}",
            "source_kind": "direct" if direct_attempt_id else "indexer",
            "direct_attempt_id": direct_attempt_id,
            "method": "Direct" if direct_attempt_id else "Indexer",
            "is_torrent": False,
            "size_bytes": size,
            "auto_grabbable": not rejected,
            "confidence": "high",
            "coverage": ["1"],
            "rejection_reason": "Wrong series" if rejected else None,
        },
        issue={
            "id": issue_id,
            "series_id": series_id,
            "issue_number": 1,
            "has_library_file": owned,
            "replacement_identity": "f" * 64 if owned else None,
        },
        rejected=rejected,
        search_log_id=1,
    )
