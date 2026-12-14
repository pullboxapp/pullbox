"""Protect existing MetronInfo during a ComicInfo-only collection import."""

from pathlib import Path
from typing import Any
from zipfile import BadZipFile, ZipFile

from pullbox.core.archive import ArchiveError, ArchiveReader, count_archive_pages
from pullbox.core.archive_metadata import ArchiveMetadataFiles, MetadataFile, read_open_zip_metadata
from pullbox.core.metadata_xml import MetadataXmlError, parse_metadata_xml
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.utilities.comicinfo import (
    ComicInfoAliasConflictError,
    merge_open_comicinfo,
    merged_comicinfo_xml_from_existing,
)


class ImportPairReviewError(ValueError):
    code = "paired_xml_review_required"

    def __init__(self, *, page_counts: tuple[int, int] | None = None) -> None:
        super().__init__(self.code)
        self.page_counts = page_counts

    def diagnostics(self) -> dict[str, object]:
        details: dict[str, object] = {"requires_paired_writer": True}
        if self.page_counts is not None:
            proposed, existing = self.page_counts
            details["page_counts"] = {
                "proposed_comicinfo": proposed,
                "existing_metroninfo": existing,
            }
        return details


def inspect_import_metadata(path: Path) -> tuple[int | None, ArchiveMetadataFiles | None]:
    reader = ArchiveReader(path)
    if reader.format == "cbz":
        try:
            with ZipFile(path) as archive:
                return count_archive_pages(archive.namelist()), _existing_pair(archive)
        except (BadZipFile, OSError):
            # As before, an unavailable page count is not placement permission.
            # The actual writer must open and validate its input before publishing.
            return None, None
    try:
        return count_archive_pages(reader.list_files()), None
    except ArchiveError:
        return None, None


def _existing_pair(archive: ZipFile) -> ArchiveMetadataFiles | None:
    names = archive.namelist()
    if not any(
        name.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].casefold() == "metroninfo.xml"
        for name in names
    ):
        return None
    try:
        files = read_open_zip_metadata(archive)
    except (OSError, ValueError, EOFError, RuntimeError, BadZipFile) as exc:
        raise ImportPairReviewError from exc
    if (
        files.metroninfo.payload is None
        or files.metroninfo.diagnostics
        or files.comicinfo.diagnostics
        or (files.comicinfo.entry_count and "comicinfo.xml" not in {n.lower() for n in names})
    ):
        raise ImportPairReviewError
    return files


def check_import_pair(
    files: ArchiveMetadataFiles, payload: dict[str, Any], path: Path
) -> tuple[str, str, bool]:
    """Compare the legacy writer's prospective result, not the raw provider payload."""
    existing = files.comicinfo.payload
    try:
        if existing is not None:
            parse_metadata_xml(existing, root_name="ComicInfo")
        rendered = merged_comicinfo_xml_from_existing(
            existing.decode("utf-8") if existing is not None else None, payload, archive_path=path
        )
    except (ComicInfoAliasConflictError, MetadataXmlError, UnicodeError) as exc:
        raise ImportPairReviewError from exc
    if rendered[1] == "replaced_malformed":
        raise ImportPairReviewError
    result = reconcile_archive_metadata(
        ArchiveMetadataFiles(
            MetadataFile("ComicInfo.xml", 1, rendered[0].encode("utf-8")), files.metroninfo
        )
    )
    if (
        result.differences
        or result.identity_conflicts
        or any(item.code != "unmapped_content" for item in result.diagnostics)
    ):
        for difference in result.differences:
            if (
                difference.entity == "issue"
                and difference.field == "page_count"
                and type(difference.comicinfo) is int
                and type(difference.metroninfo) is int
            ):
                raise ImportPairReviewError(
                    page_counts=(difference.comicinfo, difference.metroninfo)
                )
        raise ImportPairReviewError
    return rendered


def render_open_import_pair(
    archive: ZipFile, payload: dict[str, Any], path: Path
) -> tuple[str, str, bool] | None:
    """Render from the actual input of the writer, including after cached preparation."""
    pair = _existing_pair(archive)
    if pair is not None:
        return check_import_pair(pair, payload, path)
    members = [
        name
        for name in archive.namelist()
        if name.replace("\\", "/").rsplit("/", 1)[-1].casefold() == "comicinfo.xml"
    ]
    if not members:
        return None
    if len(members) != 1 or members[0].casefold() != "comicinfo.xml":
        raise ImportPairReviewError
    try:
        return merge_open_comicinfo(archive, payload, path)
    except ComicInfoAliasConflictError as exc:
        raise ImportPairReviewError from exc
