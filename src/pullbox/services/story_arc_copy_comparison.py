"""Read-only, on-demand explanations for a pair of already fingerprinted arc files."""

from __future__ import annotations

import hashlib
import io
import os
import stat
import zlib
from collections import Counter
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

from pullbox.config import get_settings
from pullbox.core.archive import ArchiveMember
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


def _manifest(file: BinaryIO, limits: ReaderResourceLimits) -> _Manifest:
    names: set[str] = set()
    members: list[ArchiveMember] = []
    digests: dict[str, bytes] = {}
    docs: dict[str, tuple[str, bytes]] = {}
    comments = {}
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
                digests[entry.filename] = h.digest()
    images = {name: digests.pop(name) for name in pages}
    for name in tuple(digests):
        for doc in _DOCS:
            if PurePosixPath(name).name.casefold() == doc.casefold():
                if doc in docs:
                    raise _ComparisonError(
                        "An archive contains multiple copies of the same metadata document."
                    )
                docs[doc] = (name, digests.pop(name))
    return _Manifest(images, docs, digests, comments)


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
        )
    return CopyDifference(
        "pages", pages, tuple(details), "Replacing uses the library file's pages for this chapter."
    )
