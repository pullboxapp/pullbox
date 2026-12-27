"""Bounded comparison of fingerprinted arc files for synchronization and review."""

from __future__ import annotations

import hashlib
import io
import os
import stat
import zlib
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

from pullbox.config import get_settings
from pullbox.core.archive import ArchiveMember
from pullbox.core.metadata_xml import MAX_METADATA_XML_BYTES, MetadataXmlError, parse_metadata_xml
from pullbox.core.page_sources.archive import validate_archive_members
from pullbox.core.page_sources.base import PageSourceError, ReaderResourceLimits

if TYPE_CHECKING:
    from typing import BinaryIO

_DOCS = ("ComicInfo.xml", "MetronInfo.xml")


@dataclass(frozen=True)
class CopyDifference:
    kind: str
    pages: str
    details: tuple[str, ...]
    consequence: str
    automatic_metadata_update: bool = False


class _ComparisonError(ValueError):
    pass


class _BoundedReader(io.BufferedReader):
    def read(self, size: int | None = -1, /) -> bytes:
        # ZipFile reads the central directory in one call before listing entries.
        requested = (
            os.fstat(self.fileno()).st_size - self.tell() if size is None or size < 0 else size
        )
        if requested > 4 * 1024 * 1024:
            raise _ComparisonError("An archive index or read exceeds the comparison limit.")
        return super().read(size)


@dataclass
class _Manifest:
    pages: dict[str, bytes]
    docs: dict[str, tuple[str, bytes]]
    extras: dict[str, bytes]
    comments: dict[str, bytes]
    valid_xml: bool


def _manifest(file: BinaryIO, limits: ReaderResourceLimits) -> _Manifest:
    names: set[str] = set()
    members: list[ArchiveMember] = []
    digests: dict[str, bytes] = {}
    docs: dict[str, tuple[str, bytes]] = {}
    comments = {}
    valid_xml = True
    with _BoundedReader(io.FileIO(os.dup(file.fileno()), "rb")) as reader:
        reader.seek(0)
        if reader.read(4) != b"PK\x03\x04":
            raise _ComparisonError("Page comparison is available for CBZ (ZIP) files only.")
        with ZipFile(reader) as archive:
            entries = archive.infolist()
            if archive.comment:
                comments[""] = archive.comment
            if len(entries) > limits.max_entries:
                raise _ComparisonError("An archive has too many entries to compare safely.")
            for entry in entries:
                name = entry.filename
                mode = stat.S_IFMT(entry.external_attr >> 16)
                is_dir = entry.is_dir()
                if (
                    name.casefold() in names
                    or name != entry.orig_filename
                    or "\\" in name
                    or mode not in (0, stat.S_IFDIR if is_dir else stat.S_IFREG)
                    or entry.flag_bits & 1
                    or entry.compress_type not in (ZIP_DEFLATED, ZIP_STORED)
                    or entry.file_size > limits.max_page_bytes
                    or (is_dir and entry.file_size)
                    or (
                        entry.file_size >= limits.compression_ratio_min_bytes
                        and entry.file_size
                        > limits.max_compression_ratio * max(1, entry.compress_size)
                    )
                ):
                    raise _ComparisonError(
                        "An entry is ambiguous, unsupported, or outside safe comparison limits."
                    )
                names.add(name.casefold())
                if entry.comment:
                    comments[name] = entry.comment
                members.append(
                    ArchiveMember(name, entry.file_size, entry.compress_size, not is_dir)
                )
            pages = validate_archive_members(members, limits)
            if not pages:
                raise _ComparisonError("One archive has no recognizable comic pages.")
            for entry in entries:
                if entry.is_dir():
                    digests[entry.filename] = b""
                    continue
                h = hashlib.sha256()
                size = 0
                with archive.open(entry) as member:
                    while chunk := member.read(1024 * 1024):
                        size += len(chunk)
                        if size > entry.file_size:
                            raise _ComparisonError("An entry exceeds its declared size.")
                        h.update(chunk)
                if size != entry.file_size:
                    raise _ComparisonError("An entry could not be read completely.")
                # Nested metadata belongs to the archive, not to the root XML pair.
                doc = next((d for d in _DOCS if entry.filename.casefold() == d.casefold()), None)
                if doc is None:
                    digests[entry.filename] = h.digest()
                    continue
                docs[doc] = (entry.filename, h.digest())
                if size > MAX_METADATA_XML_BYTES:
                    valid_xml = False
                else:
                    try:
                        parse_metadata_xml(archive.read(entry), root_name=doc.removesuffix(".xml"))
                    except MetadataXmlError:
                        valid_xml = False
    images = {name: digests.pop(name) for name in pages}
    return _Manifest(images, docs, digests, comments, valid_xml)


def _count(n: int) -> str:
    return f"{n:,} page{'s' if n != 1 else ''}"


def compare_arc_contents(arc: BinaryIO, library: BinaryIO) -> CopyDifference:
    """Hash the uncompressed members in bounded chunks; never unpack to disk."""
    try:
        limits = ReaderResourceLimits.from_settings(get_settings())
        old, new = _manifest(arc, limits), _manifest(library, limits)
    except (
        _ComparisonError,
        PageSourceError,
        BadZipFile,
        OSError,
        ValueError,
        EOFError,
        zlib.error,
        NotImplementedError,
    ) as exc:
        detail = (
            str(exc)
            if isinstance(exc, (_ComparisonError, PageSourceError))
            else "One archive could not be read completely."
        )
        return CopyDifference(
            "unverified",
            "The archives differ, but Pullbox could not verify whether the pages changed.",
            (detail,),
            "Keep the current copy if you are unsure.",
        )
    a, b = list(old.pages.values()), list(new.pages.values())
    details = []
    for doc in _DOCS:
        if old.docs.get(doc) != new.docs.get(doc):
            change = (
                "added" if doc not in old.docs else "removed" if doc not in new.docs else "updated"
            )
            details.append(f"{doc} {change}.")
    if old.extras != new.extras:
        details.append("Other archive files differ.")
    if old.comments != new.comments:
        details.append("Archive comments differ.")
    if len(a) != len(b):
        pages = (
            f"The arc copy contains {_count(len(a))}; the library file contains {_count(len(b))}."
        )
    elif a != b:
        pages = (
            "The same page images appear in a different order."
            if Counter(a) == Counter(b)
            else "The page count is unchanged, but the images have different content."
        )
    else:
        pages = (
            "The single page is identical."
            if len(a) == 1
            else f"All {_count(len(a))} are identical and in the same reading order."
        )
        renamed = list(old.pages) != list(new.pages)
        if renamed:
            details.append("Page filenames or folder paths changed.")
        if not details:
            return CopyDifference(
                "packaging",
                pages,
                ("Only the archive packaging differs.",),
                "No replacement is needed for reading.",
            )
        other = renamed or old.extras != new.extras or old.comments != new.comments
        return CopyDifference(
            "other" if other else "metadata",
            pages,
            tuple(details),
            "Replace only if you want the library file's changes in the arc copy."
            if other
            else "Replace only if you want the library file's embedded metadata in the arc copy.",
            automatic_metadata_update=(
                not other
                and old.valid_xml
                and new.valid_xml
                and all(
                    doc in new.docs and new.docs[doc][0] == name
                    for doc, (name, _) in old.docs.items()
                )
            ),
        )
    return CopyDifference(
        "pages", pages, tuple(details), "Replacing uses the library file's pages for this chapter."
    )
