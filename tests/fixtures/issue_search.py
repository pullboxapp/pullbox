"""Deterministic local Issue Search snapshot shared by the browser tests and UI preview."""

from dataclasses import dataclass
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

from pullbox.models.library import MatchConfidence
from pullbox.services.search_scoring import match_confidence_rank
from pullbox.ui import table_sorting
from pullbox.ui.table_sorting import RowBinding, SortColumn, normalize_sort

UI = Path(table_sorting.__file__).parent


@dataclass(frozen=True)
class Release:
    key: str
    title: str
    source: str
    method: str
    size: int | None
    confidence: str | None
    quality: int
    coverage: str = "Single issue"
    action: str = "Grab"
    reason: str = ""


COLUMNS: tuple[SortColumn[RowBinding[Release]], ...] = (
    SortColumn(
        "confidence",
        "Match",
        kind="rank",
        first="desc",
        binding=lambda r: (
            -match_confidence_rank(r.confidence) if r.confidence in MatchConfidence else None
        ),
    ),
    SortColumn("title", "Release", first="asc", binding=lambda r: r.title.casefold()),
    SortColumn("source", "Source", first="asc", binding=lambda r: r.source.casefold()),
    SortColumn("method", "Method", first="asc", binding=lambda r: r.method.casefold()),
    SortColumn("coverage", "Coverage"),
    SortColumn("quality", "Quality", align="right"),
    SortColumn("size", "Size", kind="bytes", align="right", first="desc", binding=lambda r: r.size),
    SortColumn("action", "Action", align="right"),
)

MATCHES = (
    Release("kite:01", "Night Signal 012.cbz", "Kite", "Torrent", 33764118, "high", 78),
    Release(
        "harbor:01",
        "Night Signal 012.cbz",
        "Harbor",
        "Usenet",
        14825000,
        "medium",
        98,
        action="Review",
        reason="Check the edition",
    ),
    Release(
        "nova:02",
        "Night Signal 010-012.cbr",
        "Nova",
        "Direct Connect",
        99195284,
        "high",
        81,
        "3 issues",
        "Review",
    ),
    Release(
        "relay:03", "Night Signal 012 (Digital).cbz", "Relay", "Direct", 33764118, "medium", 84
    ),
    Release(
        "nova:04", "Night Signal 012 (2K).cbz", "Nova", "Direct Connect", 47431000, "medium", 93
    ),
    Release("harbor:05", "Night Signal #12.cbr", "Harbor", "Usenet", None, "low", 89),
    Release(
        "kite:06",
        "Night Signal 012 (Retail).cbz",
        "Kite",
        "Torrent",
        0,
        None,
        70,
        action="Details",
        reason="No file data available",
    ),
    Release("beacon:07", "Night Signal 012 (2024).cbz", "Beacon", "Usenet", 33764117, "high", 80),
    Release(
        "relay:08",
        "Night Signal 011-012.cbz",
        "Relay",
        "Direct",
        75002000,
        "high",
        95,
        "2 issues",
        "Review",
    ),
    Release("beacon:09", "Night Signal #012 (HD).cbr", "Beacon", "Usenet", 50100000, "low", 76),
    Release("kite:10", "Night Signal 12 (Cover B).cbz", "Kite", "Torrent", None, "medium", 87),
    Release(
        "nova:11",
        "Night Signal 012 (Digital).cbr",
        "Nova",
        "Direct Connect",
        28500000,
        "medium",
        90,
    ),
    Release("harbor:12", "Night Signal #12 (2K).cbz", "Harbor", "Usenet", 62100000, "low", 91),
    Release("relay:13", "Night Signal 12.cbz", "Relay", "Direct", 19400000, "high", 82),
)
REJECTED = (
    Release(
        "relay:01",
        "Night Signal 013.cbz",
        "Relay",
        "Direct",
        39800000,
        "low",
        83,
        action="Details",
        reason="Wrong issue number",
    ),
    Release(
        "kite:03",
        "Night Signal 012.cbr",
        "Kite",
        "Torrent",
        None,
        None,
        52,
        action="Details",
        reason="Different series year",
    ),
    *(
        Release(
            key,
            f"Night Signal {issue:03}.cbz",
            source,
            method,
            (issue + 32) * 1024000,
            "low",
            62,
            action="Details",
            reason="Wrong issue number",
        )
        for key, issue, source, method in (
            ("nova:21", 11, "Nova", "Direct Connect"),
            ("beacon:21", 13, "Beacon", "Usenet"),
            ("relay:21", 9, "Relay", "Direct"),
            ("kite:21", 4, "Kite", "Torrent"),
            ("nova:22", 10, "Nova", "Direct Connect"),
            ("harbor:21", 13, "Harbor", "Usenet"),
            ("relay:22", 11, "Relay", "Direct"),
            ("beacon:22", 10, "Beacon", "Usenet"),
            ("harbor:22", 11, "Harbor", "Usenet"),
            ("relay:23", 8, "Relay", "Direct"),
        )
    ),
)


ARRIVALS = {
    "Matches": (
        MATCHES[0],  # A repeated provider record, followed by a distinct same-title release.
        Release("nova:01", "Night Signal 012.cbz", "Nova", "Direct Connect", 123700000, "high", 87),
    ),
    "Rejected": (
        Release(
            "beacon:23",
            "Night Signal 014.cbz",
            "Beacon",
            "Usenet",
            52000000,
            "low",
            86,
            action="Details",
            reason="Wrong issue number",
        ),
    ),
}


def _display_size(size: int | None) -> str:
    if size is None:
        return "—"
    if size < 1024:
        return f"{size} B"
    if size < 1024**2:
        return f"{size / 1024:.1f} KiB"
    return f"{size / 1024**2:.1f} MiB"


def render_fixture() -> str:
    template = Environment(loader=FileSystemLoader(UI / "templates"), autoescape=True).from_string(
        Path(__file__).with_suffix(".html").read_text()
    )
    return template.render(
        columns=COLUMNS,
        applied=normalize_sort(COLUMNS, None, default=None),
        display_size=_display_size,
        panels={"Matches": MATCHES, "Rejected": REJECTED},
        arrivals=ARRIVALS,
        values=lambda row: {
            column.key: column.binding(row) for column in COLUMNS if column.binding
        },
        version=(UI / "static/js/table-sort.js").stat().st_mtime_ns,
    )
