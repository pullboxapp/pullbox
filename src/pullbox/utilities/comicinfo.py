"""ComicInfo.xml generation and embedding for comic archives.

Generates ComicInfo.xml metadata files following the standard schema
and embeds them into CBZ archives. Reused by the mass convert pipeline
(UT-2) and DDL metadata embedding (Sprint 9).

ComicInfo.xml spec: https://anansi-project.github.io/docs/comicinfo/schemas/v2.1
"""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any

import structlog
from defusedxml.common import DefusedXmlException

from pullbox.core.archive import metadata_members
from pullbox.core.archive_metadata import ArchiveMetadataFiles, read_open_zip_metadata
from pullbox.core.archive_metadata_fields import (
    COMICINFO_ALIASES,
    normalize_comicinfo_aliases,
    plain_comicinfo_field,
)
from pullbox.core.comicinfo_sanitizer import scrub_stale_retailer_value
from pullbox.core.file_publication import publish_file_without_overwrite
from pullbox.core.metadata_xml import MetadataXmlError, parse_metadata_xml
from pullbox.core.metroninfo_schema import validate_metroninfo_xml
from pullbox.core.xml_security import parse_untrusted_xml

logger = structlog.get_logger(__name__)

# Fields and their expected types. Order follows the ComicInfo schema convention.
_STRING_FIELDS = (
    "Series",
    "Number",
    "Title",
    "Summary",
    "Writer",
    "Penciller",
    "Inker",
    "Colorist",
    "Letterer",
    "CoverArtist",
    "Editor",
    "Publisher",
    "Imprint",
    "Genre",
    "Tags",
    "Web",
    "Notes",
    "Format",
    "LanguageISO",
    "AgeRating",
    "StoryArc",
    "SeriesGroup",
    "AlternateSeries",
)

_INT_FIELDS = (
    "Year",
    "Month",
    "Day",
    "PageCount",
    "Count",
    "Volume",
    "AlternateCount",
)

_KNOWN_FIELDS = frozenset(_STRING_FIELDS + _INT_FIELDS)
_PULLBOX_AUTHORITATIVE_FIELDS = frozenset(
    {
        "Series",
        "Number",
        "Title",
        "Summary",
        "Writer",
        "Penciller",
        "Inker",
        "Colorist",
        "Letterer",
        "CoverArtist",
        "Editor",
        "Publisher",
        "Year",
        "Month",
        "Day",
        "PageCount",
        "Count",
        "Volume",
        "Web",
        "Notes",
    }
)
ComicInfoProgressCallback = Callable[[str, int, int, str], None]
type ComicInfoOutput = tuple[dict[str, bytes], str, bool]
ComicInfoPairRenderer = Callable[[zipfile.ZipFile, dict[str, Any], Path], ComicInfoOutput]
_COMICINFO_MATERIALIZE_CHUNK_SIZE = 1024 * 1024
_RETAILER_SCRUBBED_FIELDS = frozenset({"Web", "Notes"})


class PreserveOriginalComicArchiveError(Exception):
    """A comparison declined a one-document write; place the original without repacking."""


class ComicInfoAliasConflictError(ValueError):
    """An import cannot safely replace an existing alternate spelling."""


def issue_web_fields(comicvine_id: int | None, stored_url: str | None) -> dict[str, Any]:
    """Fill a missing Web from the issue's own identity, not a series or other provider ID."""
    url = (stored_url or "").strip()
    if not url and comicvine_id is not None and comicvine_id > 0:
        url = f"https://comicvine.gamespot.com/issue/4000-{comicvine_id}/"
    return {"Web": url, "_keep_existing_web": True} if url else {"Web": None}


def _archive_identity(stat: os.stat_result) -> tuple[int, ...]:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _normalize_comicinfo_value(
    field: str,
    value: Any,
    *,
    log_invalid: bool = True,
) -> str | None:
    """Normalize a ComicInfo field value for XML output."""
    if field in _STRING_FIELDS:
        if value is None:
            return None
        normalized = str(value).strip()
        return normalized or None

    if field in _INT_FIELDS:
        if value is None or str(value).strip() == "":
            return None
        try:
            int_val = int(value)
        except (ValueError, TypeError):
            if log_invalid:
                logger.warning(
                    "comicinfo_invalid_numeric",
                    field=field,
                    value=value,
                )
            return None

        if field == "Month" and (int_val < 1 or int_val > 12):
            if log_invalid:
                logger.warning("comicinfo_invalid_month", value=int_val)
            return None
        if field == "Day" and (int_val < 1 or int_val > 31):
            if log_invalid:
                logger.warning("comicinfo_invalid_day", value=int_val)
            return None

        return str(int_val)

    return None


def _build_comicinfo_tree(
    data: dict[str, Any],
    *,
    extra_nodes: list[ET.Element] | None = None,
) -> ET.Element:
    """Build a ComicInfo XML tree from known field data plus preserved extras."""
    root = ET.Element("ComicInfo")

    for field in _STRING_FIELDS:
        normalized = _normalize_comicinfo_value(field, data.get(field))
        if normalized is not None:
            ET.SubElement(root, field).text = normalized

    for field in _INT_FIELDS:
        normalized = _normalize_comicinfo_value(field, data.get(field))
        if normalized is not None:
            ET.SubElement(root, field).text = normalized

    for node in extra_nodes or []:
        root.append(deepcopy(node))

    tree = ET.ElementTree(root)
    ET.indent(tree, space="  ")
    return root


def _parse_existing_comicinfo(
    xml_content: bytes | str,
    incoming: dict[str, Any],
) -> tuple[dict[str, str], list[ET.Element], bool]:
    """Parse existing ComicInfo.xml into known-field data plus extra nodes."""
    root = parse_untrusted_xml(xml_content)
    if any(len(root.findall(tag)) > 1 for tag in COMICINFO_ALIASES.values()):
        raise ComicInfoAliasConflictError
    aliased = {tag for alias, tag in COMICINFO_ALIASES.items() if root.find(alias) is not None}
    if aliased:
        # The legacy parser drops comments. Check the original nodes before
        # treating an alias as plain text or removing a redundant copy.
        try:
            root = parse_metadata_xml(xml_content, root_name="ComicInfo", preserve_misc=True)
        except MetadataXmlError as exc:
            raise ComicInfoAliasConflictError from exc
        normalize_comicinfo_aliases(root)
        for tag in aliased:
            nodes = root.findall(tag)
            proposed = _normalize_comicinfo_value(tag, incoming.get(tag))
            if (
                len(nodes) != 1
                or not plain_comicinfo_field(nodes[0])
                or (proposed is not None and proposed != nodes[0].text)
            ):
                raise ComicInfoAliasConflictError
    existing_data: dict[str, str] = {}
    extra_nodes: list[ET.Element] = []

    for child in list(root):
        tag = child.tag
        if tag in _KNOWN_FIELDS:
            normalized = _normalize_comicinfo_value(tag, child.text, log_invalid=False)
            if normalized is not None:
                existing_data[tag] = normalized
        else:
            extra_nodes.append(child)

    return existing_data, extra_nodes, bool(aliased)


def _merge_comicinfo_data(
    existing_data: dict[str, str],
    incoming_data: dict[str, Any],
) -> dict[str, str]:
    """Merge existing archive metadata with Pullbox metadata."""
    merged: dict[str, str] = {}

    for field in _STRING_FIELDS + _INT_FIELDS:
        existing_value = _normalize_comicinfo_value(
            field,
            existing_data.get(field),
            log_invalid=False,
        )
        incoming_value = _normalize_comicinfo_value(field, incoming_data.get(field))

        if field in _RETAILER_SCRUBBED_FIELDS:
            scrubbed_existing = scrub_stale_retailer_value(existing_value)
            scrubbed_incoming = scrub_stale_retailer_value(incoming_value)
            existing_value = scrubbed_existing if isinstance(scrubbed_existing, str) else None
            incoming_value = scrubbed_incoming if isinstance(scrubbed_incoming, str) else None

        if field == "Web" and incoming_data.get("_keep_existing_web"):
            final_value = existing_value or incoming_value
        elif field in _PULLBOX_AUTHORITATIVE_FIELDS:
            final_value = incoming_value or existing_value
        else:
            final_value = existing_value or incoming_value

        if final_value is not None:
            merged[field] = final_value

    return merged


def generate_comicinfo_xml(data: dict[str, Any]) -> str:
    """Generate a ComicInfo.xml string from a metadata dict.

    Fields with empty string or None values are omitted. Numeric fields
    are validated (Month 1-12, Day 1-31) and omitted with a warning if
    invalid. HTML entities in values are automatically escaped by
    ElementTree.

    Args:
        data: Dict of ComicInfo field names to values.

    Returns:
        XML string with declaration, ready to write to a file.
    """
    root = _build_comicinfo_tree(_scrub_retailer_fields(data))
    xml_str = '<?xml version="1.0" encoding="utf-8"?>\n'
    xml_str += ET.tostring(root, encoding="unicode")
    return xml_str


def _scrub_retailer_fields(data: dict[str, Any]) -> dict[str, Any]:
    """Remove stale retailer values from ComicInfo Web/Notes fields."""
    cleaned = dict(data)
    for field in _RETAILER_SCRUBBED_FIELDS:
        cleaned[field] = scrub_stale_retailer_value(cleaned.get(field))
    return cleaned


def _serialize_comicinfo_root(root: ET.Element) -> str:
    tree = ET.ElementTree(root)
    ET.indent(tree, space="  ")
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="unicode")


def merged_comicinfo_xml_from_existing(
    existing_xml: bytes | str | None,
    data: dict[str, Any],
    *,
    archive_path: Path,
) -> tuple[str, str, bool]:
    """Return merged ComicInfo XML, merge mode, and whether existing XML was unchanged."""
    if existing_xml is None:
        return generate_comicinfo_xml(data), "generated", False

    try:
        existing_data, extra_nodes, canonicalized = _parse_existing_comicinfo(existing_xml, data)
        merged_data = _merge_comicinfo_data(existing_data, data)
        merged_root = _build_comicinfo_tree(merged_data, extra_nodes=extra_nodes)
        xml_content = _serialize_comicinfo_root(merged_root)
        current_root = _build_comicinfo_tree(existing_data, extra_nodes=extra_nodes)
        unchanged = not canonicalized and _serialize_comicinfo_root(current_root) == xml_content
        return xml_content, "merged", unchanged
    except (ET.ParseError, DefusedXmlException):
        logger.warning("comicinfo_existing_malformed", path=str(archive_path))
        return generate_comicinfo_xml(data), "replaced_malformed", False


def _metron_page_update(payload: bytes | None, pages: int | None) -> bytes | None:
    """Update only an existing, unambiguous MetronInfo, never a nested original."""
    if not pages or payload is None:
        return None
    root = parse_metadata_xml(payload, root_name="MetronInfo", preserve_misc=True)
    nodes = root.findall("PageCount")
    if len(nodes) > 1 or any(n.attrib or len(n) for n in nodes):
        raise MetadataXmlError("ambiguous_page_count")
    if nodes and nodes[0].text == str(pages):
        return None
    validate_metroninfo_xml(payload)
    node = nodes[0] if nodes else ET.SubElement(root, "PageCount")
    node.text = str(pages)
    output: bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    validate_metroninfo_xml(output)
    return output


def render_comicinfo_documents(
    files: ArchiveMetadataFiles, data: dict[str, Any], path: Path
) -> ComicInfoOutput:
    """Render the exact documents the ZIP writer will replace in one operation."""
    pages = files.file_page_count
    xml, mode, unchanged = merged_comicinfo_xml_from_existing(
        files.comicinfo.payload, {**data, "PageCount": pages}, archive_path=path
    )
    documents = {"ComicInfo.xml": xml.encode("utf-8")}
    # A legacy ComicInfo-only write must not create a second document unless
    # a MetronInfo already exists. Keep nested source documents untouched.
    if files.metroninfo.diagnostics:
        raise MetadataXmlError("ambiguous_metroninfo")
    if replacement := _metron_page_update(files.metroninfo.payload, pages):
        documents["MetronInfo.xml"] = replacement
        unchanged = False
    return documents, mode, unchanged


def _render_open_comicinfo(
    src: zipfile.ZipFile,
    data: dict[str, Any],
    path: Path,
    pair_renderer: ComicInfoPairRenderer | None,
) -> ComicInfoOutput:
    if pair_renderer is not None:
        documents, mode, unchanged = pair_renderer(src, data, path)
    else:
        files = read_open_zip_metadata(src, inspect_pages=True)
        documents, mode, unchanged = merge_open_comicinfo(src, data, path, files)
    return (
        documents,
        mode,
        unchanged and any(n.casefold() == "comicinfo.xml" for n in src.namelist()),
    )


def _retained_entries(src: zipfile.ZipFile, documents: dict[str, bytes]) -> list[zipfile.ZipInfo]:
    replaced = {name.casefold() for name in documents}
    return [item for item in src.infolist() if item.filename.casefold() not in replaced]


def merge_open_comicinfo(
    src: zipfile.ZipFile, data: dict[str, Any], path: Path, files: ArchiveMetadataFiles
) -> ComicInfoOutput:
    """Protect ambiguous or malformed primary copies during legacy updates."""
    members = metadata_members(src.infolist(), "ComicInfo.xml", lambda item: item.filename).all
    member = files.comicinfo
    if member.diagnostics:
        raise ComicInfoAliasConflictError
    if member.payload is not None and (
        len(members) > 1 or members[0].filename.casefold() != "comicinfo.xml"
    ):
        # Never regenerate a malformed primary from scratch when another copy exists.
        try:
            parse_metadata_xml(member.payload, root_name="ComicInfo")
        except MetadataXmlError as exc:
            raise ComicInfoAliasConflictError from exc
    # Keep the original byte order for the shared XML parser's UTF-16 handling.
    return render_comicinfo_documents(files, data, path)


def _create_archive_stage(parent: Path, named: Path | None) -> tuple[int, str]:
    if named is None:
        return tempfile.mkstemp(suffix=".cbz", dir=parent)
    named.parent.mkdir(parents=True, exist_ok=True)
    named.unlink(missing_ok=True)
    return os.open(named, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600), str(named)


def preserve_archive_mode(fd: int, source_mode: int) -> None:
    """Preserve ordinary access bits without copying special bits onto a new archive."""
    wanted = source_mode & 0o777
    current = stat.S_IMODE(os.fstat(fd).st_mode)
    if current == wanted:
        return
    try:
        os.fchmod(fd, wanted)
    except OSError as exc:
        # A share can reject chmod. Publish a more restrictive file, never a broader one.
        if current & ~wanted:
            raise
        logger.warning("comicinfo_permissions_not_restored", errno=exc.errno)


def embed_comicinfo_in_cbz(
    cbz_path: Path,
    data: dict[str, Any],
    *,
    temp_path: Path | None = None,
    progress_callback: ComicInfoProgressCallback | None = None,
    pair_renderer: ComicInfoPairRenderer | None = None,
    before_publish: Callable[[Path], None] | None = None,
) -> bool:
    """Embed or merge ComicInfo.xml in a CBZ archive.

    If a ComicInfo.xml already exists, Pullbox merges into it instead of
    replacing it blindly. Pullbox-authoritative fields win when Pullbox has a
    value; existing values for other fields are preserved. Malformed existing
    ComicInfo.xml is replaced with a fresh Pullbox-generated document.
    Archive integrity (all other files) is preserved.

    Args:
        cbz_path: Path to the CBZ file.
        data: Dict of ComicInfo field names to values.

    Raises:
        FileNotFoundError: If cbz_path doesn't exist.
    """
    if not cbz_path.exists():
        raise FileNotFoundError(f"CBZ file not found: {cbz_path}")

    with zipfile.ZipFile(cbz_path, "r") as src:
        documents, merge_mode, unchanged = _render_open_comicinfo(
            src, data, cbz_path, pair_renderer
        )
    if unchanged:
        _emit_comicinfo_progress(
            progress_callback,
            "rewriting",
            1,
            1,
            "entries",
        )
        logger.info(
            "comicinfo_embed_skipped_noop",
            path=str(cbz_path),
            series=data.get("Series", ""),
        )
        return False

    # Create a temp file alongside the original to avoid corruption
    tmp_fd, tmp_path_str = _create_archive_stage(cbz_path.parent, temp_path)

    try:
        tmp_path = Path(tmp_path_str)

        with (
            cbz_path.open("rb") as original,
            zipfile.ZipFile(original) as src,
            zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as dst,
        ):
            source_mode = os.fstat(original.fileno()).st_mode
            documents, merge_mode, _ = _render_open_comicinfo(src, data, cbz_path, pair_renderer)
            entries = _retained_entries(src, documents)
            total_entries = len(entries) + len(documents)
            for index, item in enumerate(entries, start=1):
                dst.writestr(item, src.read(item))
                _emit_comicinfo_progress(
                    progress_callback,
                    "rewriting",
                    index,
                    total_entries,
                    "entries",
                )

            for name, payload in documents.items():
                dst.writestr(name, payload)
            _emit_comicinfo_progress(
                progress_callback,
                "rewriting",
                total_entries,
                total_entries,
                "entries",
            )

        # Atomic replace
        preserve_archive_mode(tmp_fd, source_mode)
        if before_publish is not None:
            before_publish(tmp_path)
        shutil.move(str(tmp_path), str(cbz_path))

        logger.info(
            "comicinfo_embedded",
            path=str(cbz_path),
            series=data.get("Series", ""),
            merge_mode=merge_mode,
            existing_found=merge_mode != "generated",
        )
        return True
    except Exception:
        # Clean up temp file on failure
        tmp_path = Path(tmp_path_str)
        if tmp_path.exists():
            tmp_path.unlink()
        raise
    finally:
        os.close(tmp_fd)


def _write_materialized_members(
    src: zipfile.ZipFile,
    path: Path,
    documents: dict[str, bytes],
    progress_callback: ComicInfoProgressCallback | None,
) -> None:
    entries = _retained_entries(src, documents)
    total = max(sum(item.file_size for item in entries), 1)
    copied = 0
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as dst:
        _emit_comicinfo_progress(progress_callback, "transferring", 0, total, "bytes")
        for item in entries:
            copied = _copy_zip_member_with_progress(
                src,
                dst,
                item,
                transferred_bytes=copied,
                total_transfer_bytes=total,
                progress_callback=progress_callback,
            )
        _emit_comicinfo_progress(progress_callback, "transferring", total, total, "bytes")
        _emit_comicinfo_progress(progress_callback, "rewriting", 0, 1, "entries")
        for name, payload in documents.items():
            dst.writestr(name, payload)
        _emit_comicinfo_progress(progress_callback, "rewriting", 1, 1, "entries")


def materialize_cbz_with_comicinfo(
    source_path: Path,
    target_path: Path,
    data: dict[str, Any],
    *,
    transfer_method: str,
    temp_path: Path | None = None,
    progress_callback: ComicInfoProgressCallback | None = None,
    pair_renderer: ComicInfoPairRenderer | None = None,
    exclusive_copy: bool = False,
    before_publish: Callable[[Path], None] | None = None,
) -> bool:
    """Copy/move a source CBZ to a target CBZ while writing authoritative ComicInfo.xml."""
    if source_path.suffix.lower() != ".cbz" or target_path.suffix.lower() != ".cbz":
        raise ValueError("ComicInfo materialization requires source and target CBZ paths.")
    if transfer_method not in {"move", "copy"}:
        raise ValueError(f"Unsupported ComicInfo materialization method: {transfer_method}")
    if exclusive_copy and transfer_method != "copy":
        raise ValueError("Exclusive placement requires a managed copy.")
    if not source_path.exists():
        raise FileNotFoundError(f"CBZ source not found: {source_path}")

    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_path_str = _create_archive_stage(target_path.parent, temp_path)

    try:
        temp_output_path = Path(tmp_path_str)
        with source_path.open("rb") as original, zipfile.ZipFile(original) as src:
            source_stat = os.fstat(original.fileno())
            identity = _archive_identity(source_stat) if exclusive_copy else None
            try:
                documents, merge_mode, _ = _render_open_comicinfo(
                    src, data, source_path, pair_renderer
                )
            except PreserveOriginalComicArchiveError:
                # Copy the exact bytes we inspected, without reopening a potentially replaced path.
                if identity is None:
                    raise ValueError("Preserving both XML files requires a managed copy.") from None
                # A verbatim copy must reject an unreadable page just as repacking it would.
                if src.testzip() is not None:
                    raise zipfile.BadZipFile(
                        "A comic archive member failed its checksum."
                    ) from None
                total_bytes = identity[2]
                original.seek(0)
                with temp_output_path.open("wb") as dst_file:
                    transferred = 0
                    while transferred < total_bytes:
                        chunk = original.read(
                            min(_COMICINFO_MATERIALIZE_CHUNK_SIZE, total_bytes - transferred)
                        )
                        if not chunk:
                            raise OSError("The archive changed during placement.") from None
                        dst_file.write(chunk)
                        transferred += len(chunk)
                        _emit_comicinfo_progress(
                            progress_callback, "transferring", transferred, total_bytes, "bytes"
                        )
                merge_mode = "preserved_archive"
            else:
                _write_materialized_members(src, temp_output_path, documents, progress_callback)

        preserve_archive_mode(tmp_fd, source_stat.st_mode)
        if before_publish is not None and merge_mode != "preserved_archive":
            before_publish(temp_output_path)
        if exclusive_copy:
            if _archive_identity(source_path.lstat()) != identity:
                raise OSError("The archive changed during placement.")
            publish_file_without_overwrite(temp_output_path, target_path)
        else:
            shutil.move(str(temp_output_path), str(target_path))
        if transfer_method == "move" and source_path.resolve(strict=False) != target_path.resolve(
            strict=False
        ):
            try:
                source_path.unlink(missing_ok=True)
            except Exception:
                # The library target is a duplicate until the source is removed.
                # Keep move semantics atomic from the caller's perspective.
                try:
                    target_path.unlink(missing_ok=True)
                except OSError:
                    logger.exception(
                        "comicinfo_materialized_target_cleanup_failed",
                        source=str(source_path),
                        target=str(target_path),
                    )
                raise

        logger.info(
            "comicinfo_materialized_cbz",
            source=str(source_path),
            target=str(target_path),
            transfer_method=transfer_method,
            series=data.get("Series", ""),
            merge_mode=merge_mode,
            existing_found=merge_mode != "generated",
        )
        return True
    except Exception:
        temp_output_path = Path(tmp_path_str)
        if temp_output_path.exists():
            temp_output_path.unlink()
        raise
    finally:
        os.close(tmp_fd)


def _copy_zip_member_with_progress(
    src: zipfile.ZipFile,
    dst: zipfile.ZipFile,
    item: zipfile.ZipInfo,
    *,
    transferred_bytes: int,
    total_transfer_bytes: int,
    progress_callback: ComicInfoProgressCallback | None,
) -> int:
    with src.open(item, "r") as src_member, dst.open(item, "w") as dst_member:
        while True:
            chunk = src_member.read(_COMICINFO_MATERIALIZE_CHUNK_SIZE)
            if not chunk:
                break
            dst_member.write(chunk)
            transferred_bytes += len(chunk)
            _emit_comicinfo_progress(
                progress_callback,
                "transferring",
                min(transferred_bytes, total_transfer_bytes),
                total_transfer_bytes,
                "bytes",
            )
    return transferred_bytes


def _emit_comicinfo_progress(
    progress_callback: ComicInfoProgressCallback | None,
    stage: str,
    current: int,
    total: int,
    unit: str,
) -> None:
    if progress_callback is None:
        return
    progress_callback(stage, current, total, unit)
