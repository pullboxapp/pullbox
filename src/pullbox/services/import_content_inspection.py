"""Import-only comic content review, without extracting page payloads."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from pullbox.core.archive import ArchiveError, ArchiveReader
from pullbox.core.archive_format import ARCHIVE_SUFFIXES, archive_format
from pullbox.core.comicinfo import parse_comicinfo
from pullbox.core.file_safety import FileSafetyError
from pullbox.core.nested_comics import DEFAULT_LIMIT, inspect_nested_comic
from pullbox.core.page_sources.base import canonical_page_names
from pullbox.core.source_metadata import (
    SourceMetadataExtractor,
    archive_entry_issue_hint_from_names,
)
from pullbox.services.import_metron_matching import metron_import_evidence
from pullbox.services.import_safety_diagnostics import build_import_safety_diagnostics

if TYPE_CHECKING:
    from pullbox.core.archive import ArchiveMember
    from pullbox.core.archive_metadata import ArchiveMetadataFiles
    from pullbox.core.file_safety import FileSafetyInspection


logger = structlog.get_logger(__name__)


def _review_member_evidence(
    path: Path, members: list[ArchiveMember], files: ArchiveMetadataFiles | None
) -> dict[str, object]:
    comic = files.comicinfo if files is not None else None
    evidence: dict[str, object] = {
        "member_index_scanned": True,
        "comicinfo_entry_count": comic.entry_count if comic else 0,
    }
    if comic and comic.entry_count:
        if comic.payload is not None and not comic.diagnostics:
            evidence["comicinfo"] = asdict(
                parse_comicinfo(comic.payload.decode("utf-8", errors="replace"))
            )
        else:
            # A declined or ambiguous member is not permission to reopen it.
            reason = comic.diagnostics[0].value if comic.diagnostics else "unreadable"
            evidence["comicinfo_error"] = f"comicinfo_{reason}"
    else:
        filename = SourceMetadataExtractor().from_release_title(
            path.name, source_path=str(path), folder_name=path.parent.name
        )
        hint = archive_entry_issue_hint_from_names(
            [member.name for member in members if member.is_regular_file and not member.is_link],
            expected_series_name=filename.series_name,
        )
        if hint is not None:
            evidence["archive_entry_issue_hint"] = hint
    return evidence


def inspect_import_content(
    path: Path,
    inspection: FileSafetyInspection,
    *,
    max_archive_size: int = DEFAULT_LIMIT,
    review_member_evidence: dict[str, object] | None = None,
) -> dict[str, object]:
    """Reuse ZIP evidence; read bounded paired XML for other comic archives.

    PDF and EPUB are not image archives and must not use this page heuristic.
    On recheck, fill the optional evidence mapping from this inspection so the
    folder and embedded identities can be evaluated without reopening the file.
    Call from a worker thread, just like archive safety inspection.
    """
    if path.suffix.lower() not in {".cbz", ".cbr", ".cb7", ".cbt"}:
        return {}
    report = next((report for report in inspection.archives if report.archive_path == path), None)
    metadata_files = None
    if report is not None and report.page_count is not None:
        page_count = report.page_count
    else:
        try:
            reader = ArchiveReader(path)
            members = reader.list_members()
            if any(
                Path(member.name.replace("\\", "/")).name.casefold()
                in {"comicinfo.xml", "metroninfo.xml"}
                for member in members
            ):
                metadata_files = reader.read_metadata_files(max_solid_scan_bytes=max_archive_size)
        except ArchiveError as exc:
            logger.warning(
                "import_archive_content_inspection_failed",
                file_name=path.name,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise FileSafetyError("Archive inspection failed", details=[str(path)]) from exc
        if review_member_evidence is not None:
            review_member_evidence.update(_review_member_evidence(path, members, metadata_files))
        page_count = len(
            canonical_page_names(
                [
                    member.name
                    for member in members
                    if member.is_regular_file and not member.is_link and member.size > 0
                ]
            )
        )
    diagnostics: dict[str, object] = {
        "content_inspection": {"version": 1, "page_count": page_count},
        "archive_format": {
            "declared": path.suffix.lower().lstrip("."),
            "detected": archive_format(path),
            "mismatch": path.suffix.lower().lstrip(".") != archive_format(path),
        },
    }
    if metadata_files is not None:
        diagnostics["metron_import"] = metron_import_evidence(metadata_files)
    # Most imports contain no wrappers. Reuse the existing ZIP inventory rather
    # than opening every ordinary CBZ a second time on a large NAS library.
    nested = (
        inspect_nested_comic(path, max_bytes=max_archive_size)
        if report is None
        or any(Path(name).suffix.casefold() in ARCHIVE_SUFFIXES for name in report.entry_names)
        else None
    )
    if nested is not None:
        diagnostics["nested_comic"] = nested
        diagnostics["file_safety"] = build_import_safety_diagnostics(
            "nested_comic_archive", code="nested_comic_archive", source="import_content"
        )
    elif page_count < 2:
        code = "archive_no_pages" if page_count == 0 else "single_page_comic"
        diagnostics["file_safety"] = build_import_safety_diagnostics(
            code,
            code=code,
            kind=code,
            source="import_content",
        )
    return diagnostics
