"""Protect existing MetronInfo during a ComicInfo-only collection import."""

from pathlib import Path
from typing import Any
from zipfile import BadZipFile, ZipFile

from pullbox.core.archive import ArchiveError, ArchiveReader, count_archive_pages
from pullbox.core.archive_metadata import ArchiveMetadataFiles, MetadataFile, read_open_zip_metadata
from pullbox.core.metadata_xml import MetadataXmlError, parse_metadata_xml
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.utilities.comicinfo import merged_comicinfo_xml_from_existing


class ImportPairReviewError(ValueError):
    code = "paired_xml_review_required"

    def __init__(self) -> None:
        super().__init__(self.code)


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
    except (MetadataXmlError, UnicodeError) as exc:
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
        raise ImportPairReviewError
    return rendered


def render_open_import_pair(
    archive: ZipFile, payload: dict[str, Any], path: Path
) -> tuple[str, str, bool] | None:
    """Render from the actual input of the writer, including after cached preparation."""
    pair = _existing_pair(archive)
    return None if pair is None else check_import_pair(pair, payload, path)
