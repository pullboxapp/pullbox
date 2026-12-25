"""Protect existing MetronInfo during a ComicInfo-only collection import."""

from pathlib import Path
from typing import Any
from zipfile import BadZipFile, ZipFile

from pullbox.core.archive import ArchiveReader, inspect_archive_page_count
from pullbox.core.archive_metadata import ArchiveMetadataFiles, MetadataFile, read_open_zip_metadata
from pullbox.core.metadata_xml import MetadataXmlError, parse_metadata_xml
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.utilities.comicinfo import (
    ComicInfoAliasConflictError,
    ComicInfoOutput,
    merge_open_comicinfo,
    render_comicinfo_documents,
)


class ImportPairReviewError(ValueError):
    code = "paired_xml_review_required"

    def __init__(self) -> None:
        super().__init__(self.code)

    def diagnostics(self) -> dict[str, object]:
        return {"requires_paired_writer": True}


def inspect_import_metadata(path: Path) -> tuple[int | None, ArchiveMetadataFiles | None]:
    reader = ArchiveReader(path)
    if reader.format == "cbz":
        try:
            with ZipFile(path) as archive:
                files = read_open_zip_metadata(archive, inspect_pages=True)
                return files.file_page_count, _existing_pair(files)
        except (BadZipFile, OSError):
            # As before, an unavailable page count is not placement permission.
            # The actual writer must open and validate its input before publishing.
            return None, None
    return inspect_archive_page_count(path), None


def _existing_pair(files: ArchiveMetadataFiles) -> ArchiveMetadataFiles | None:
    if not files.metroninfo.entry_count and not files.metroninfo.diagnostics:
        return None
    if (
        files.metroninfo.payload is None
        or files.metroninfo.diagnostics
        or files.comicinfo.diagnostics
    ):
        raise ImportPairReviewError
    return files


def check_import_pair(
    files: ArchiveMetadataFiles, payload: dict[str, Any], path: Path
) -> ComicInfoOutput:
    """Compare the legacy writer's prospective result, not the raw provider payload."""
    existing = files.comicinfo.payload
    try:
        if existing is not None:
            parse_metadata_xml(existing, root_name="ComicInfo")
        rendered = render_comicinfo_documents(files, payload, path)
    except (ComicInfoAliasConflictError, MetadataXmlError, UnicodeError) as exc:
        raise ImportPairReviewError from exc
    if rendered[1] == "replaced_malformed":
        raise ImportPairReviewError
    result = reconcile_archive_metadata(
        ArchiveMetadataFiles(
            MetadataFile("ComicInfo.xml", 1, rendered[0]["ComicInfo.xml"]),
            MetadataFile(
                "MetronInfo.xml", 1, rendered[0].get("MetronInfo.xml", files.metroninfo.payload)
            ),
        )
    )
    if (
        result.differences
        or result.identity_conflicts
        or any(item.code != "unmapped_content" for item in result.diagnostics)
    ):
        raise ImportPairReviewError
    return rendered


def render_open_import_pair(
    archive: ZipFile, payload: dict[str, Any], path: Path
) -> ComicInfoOutput:
    """Render from the actual input of the writer, including after cached preparation."""
    try:
        files = read_open_zip_metadata(archive, inspect_pages=True)
    except (OSError, ValueError, EOFError, RuntimeError, BadZipFile) as exc:
        raise ImportPairReviewError from exc
    pair = _existing_pair(files)
    if pair is not None:
        return check_import_pair(pair, payload, path)
    try:
        return merge_open_comicinfo(archive, payload, path, files)
    except ComicInfoAliasConflictError as exc:
        raise ImportPairReviewError from exc
