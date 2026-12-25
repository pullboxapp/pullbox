"""Archive reader for comic book files (CBZ, CBR, CB7, CBT).

Provides a unified interface for reading comic book archives regardless
of underlying format. Detects recognized container headers before the suffix.
All archive operations run synchronously — callers should use a thread
pool executor for CPU-bound work.
"""

from __future__ import annotations

import tarfile
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from stat import S_ISLNK, S_ISREG
from typing import TYPE_CHECKING

import structlog

from pullbox.core.archive_format import archive_format
from pullbox.core.comicinfo import ComicInfoData, parse_comicinfo
from pullbox.core.rar_backend import RarBackendUnavailableError, configure_rarfile_backend

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from pullbox.core.archive_metadata import ArchiveMetadataFiles

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class MetadataMembers[T]:
    """Check every member for safety, but only compare copies at the authoritative level."""

    all: list[T]
    candidates: list[T]


def metadata_members[T](
    entries: Iterable[T], document: str, filename: Callable[[T], str]
) -> MetadataMembers[T]:
    """Prefer root XML independently per format. Never break ties by depth or order."""
    wanted = document.casefold()
    matches, roots = [], []
    for entry in entries:
        name = filename(entry).replace("\\", "/")
        if name.rstrip("/").rsplit("/", 1)[-1].casefold() == wanted:
            matches.append(entry)
            if "/" not in name:
                roots.append(entry)
    return MetadataMembers(matches, roots or matches)


def comicinfo_member_name(names: Iterable[str]) -> str | None:
    """Legacy matching readers must not infer an identity from ambiguous XML."""
    from pullbox.core.file_safety import has_archive_member_path_traversal

    members = metadata_members(names, "ComicInfo.xml", str)
    if len(members.candidates) != 1 or any(
        has_archive_member_path_traversal(name) for name in members.all
    ):
        return None
    return members.candidates[0]


class ArchiveError(Exception):
    """Raised when an archive cannot be read or is corrupt."""


class ArchiveResourceLimitError(ArchiveError):
    """Raised when a bounded member read exceeds its declared safety limit."""


@dataclass(frozen=True, slots=True)
class ArchiveMember:
    """Format-neutral archive metadata used for pre-extraction safety budgets."""

    name: str
    size: int
    compressed_size: int | None
    is_regular_file: bool
    is_link: bool = False


class ArchiveReader:
    """Unified reader for CBZ, CBR, CB7, and CBT comic archives.

    Args:
        path: Path to the archive file.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._extension = "." + archive_format(path)

    @property
    def path(self) -> Path:
        return self._path

    @property
    def format(self) -> str:
        """Return the detected comic container format."""
        return self._extension.lstrip(".")

    def list_files(self) -> list[str]:
        """List all files in the archive."""
        log = logger.bind(path=str(self._path), format=self.format)
        log.debug("archive_list_files")

        try:
            if self._extension == ".cbz":
                return self._list_zip()
            if self._extension == ".cbr":
                return self._list_rar()
            if self._extension == ".cb7":
                return self._list_7z()
            if self._extension == ".cbt":
                return self._list_tar()
        except ArchiveError:
            raise
        except Exception as exc:
            log.error("archive_list_failed", error=str(exc))
            raise ArchiveError(f"Failed to list archive: {exc}") from exc

        raise ArchiveError(f"Unsupported format: {self._extension}")

    def list_members(self) -> list[ArchiveMember]:
        """List bounded-validation metadata without extracting member payloads."""
        try:
            if self._extension == ".cbz":
                return self._members_zip()
            if self._extension == ".cbr":
                return self._members_rar()
            if self._extension == ".cb7":
                return self._members_7z()
            if self._extension == ".cbt":
                return self._members_tar()
        except ArchiveError:
            raise
        except Exception as exc:
            raise ArchiveError("Failed to inspect comic archive members.") from exc
        raise ArchiveError(f"Unsupported format: {self._extension}")

    def read_file(self, name: str, *, max_bytes: int | None = None) -> bytes:
        """Read a specific file from the archive by name."""
        log = logger.bind(path=str(self._path), file=name)
        log.debug("archive_read_file")

        try:
            if self._extension == ".cbz":
                return self._read_zip(name, max_bytes=max_bytes)
            if self._extension == ".cbr":
                return self._read_rar(name, max_bytes=max_bytes)
            if self._extension == ".cb7":
                return self._read_7z(name, max_bytes=max_bytes)
            if self._extension == ".cbt":
                return self._read_tar(name, max_bytes=max_bytes)
        except ArchiveError:
            raise
        except Exception as exc:
            log.error("archive_read_failed", error=str(exc), file=name)
            raise ArchiveError(f"Failed to read '{name}': {exc}") from exc

        raise ArchiveError(f"Unsupported format: {self._extension}")

    def read_comicinfo(self, *, entries: list[str] | None = None) -> ComicInfoData | None:
        """Extract and parse ComicInfo.xml from the archive.

        Returns ``None`` if the archive does not contain a ComicInfo.xml.
        """
        files = entries if entries is not None else self.list_files()

        comicinfo_name = comicinfo_member_name(files)

        if comicinfo_name is None:
            return None

        xml_bytes = self.read_file(comicinfo_name)
        return parse_comicinfo(xml_bytes.decode("utf-8", errors="replace"))

    def read_metadata_files(
        self, *, max_solid_scan_bytes: int = 2000 * 1024 * 1024
    ) -> ArchiveMetadataFiles:
        """Read ComicInfo and MetronInfo together without changing legacy readers."""
        from pullbox.core.archive_metadata import read_archive_metadata

        return read_archive_metadata(
            self._path, self.format, max_solid_scan_bytes=max_solid_scan_bytes
        )

    # -- CBZ (ZIP) ----------------------------------------------------------

    def _list_zip(self) -> list[str]:
        try:
            with zipfile.ZipFile(self._path, "r") as zf:
                return zf.namelist()
        except zipfile.BadZipFile as exc:
            raise ArchiveError(f"Corrupt CBZ file: {exc}") from exc

    def _members_zip(self) -> list[ArchiveMember]:
        try:
            with zipfile.ZipFile(self._path, "r") as archive:
                return [
                    ArchiveMember(
                        name=info.filename,
                        size=max(0, info.file_size),
                        compressed_size=max(0, info.compress_size),
                        is_regular_file=not info.is_dir() and not S_ISLNK(info.external_attr >> 16),
                        is_link=S_ISLNK(info.external_attr >> 16),
                    )
                    for info in archive.infolist()
                ]
        except zipfile.BadZipFile as exc:
            raise ArchiveError(f"Corrupt CBZ file: {exc}") from exc

    def _read_zip(self, name: str, *, max_bytes: int | None) -> bytes:
        try:
            with zipfile.ZipFile(self._path, "r") as zf, zf.open(name, "r") as member:
                return _read_bounded(member, max_bytes)
        except zipfile.BadZipFile as exc:
            raise ArchiveError(f"Corrupt CBZ file: {exc}") from exc
        except KeyError:
            raise ArchiveError(f"File not found in archive: {name}") from None

    # -- CBR (RAR) ----------------------------------------------------------

    def _list_rar(self) -> list[str]:
        try:
            import rarfile  # type: ignore[import-untyped]
        except ImportError:
            raise ArchiveError("rarfile package required for CBR support") from None

        try:
            configure_rarfile_backend()
            with rarfile.RarFile(self._path, "r") as rf:
                return list(rf.namelist())
        except RarBackendUnavailableError as exc:
            raise ArchiveError(str(exc)) from exc
        except rarfile.BadRarFile as exc:
            raise ArchiveError(f"Corrupt CBR file: {exc}") from exc

    def _members_rar(self) -> list[ArchiveMember]:
        try:
            import rarfile
        except ImportError:
            raise ArchiveError("rarfile package required for CBR support") from None

        try:
            configure_rarfile_backend()
            with rarfile.RarFile(self._path, "r") as archive:
                return [
                    ArchiveMember(
                        name=info.filename,
                        size=max(0, int(info.file_size)),
                        compressed_size=max(0, int(info.compress_size)),
                        is_regular_file=bool(info.is_file()) and not bool(info.is_symlink()),
                        is_link=bool(info.is_symlink()),
                    )
                    for info in archive.infolist()
                ]
        except RarBackendUnavailableError as exc:
            raise ArchiveError(str(exc)) from exc
        except rarfile.BadRarFile as exc:
            raise ArchiveError(f"Corrupt CBR file: {exc}") from exc

    def _read_rar(self, name: str, *, max_bytes: int | None) -> bytes:
        try:
            import rarfile
        except ImportError:
            raise ArchiveError("rarfile package required for CBR support") from None

        try:
            configure_rarfile_backend()
            with rarfile.RarFile(self._path, "r") as rf, rf.open(name, "r") as member:
                return _read_bounded(member, max_bytes)
        except RarBackendUnavailableError as exc:
            raise ArchiveError(str(exc)) from exc
        except rarfile.BadRarFile as exc:
            raise ArchiveError(f"Corrupt CBR file: {exc}") from exc
        except KeyError:
            raise ArchiveError(f"File not found in archive: {name}") from None

    # -- CB7 (7z) -----------------------------------------------------------

    def _list_7z(self) -> list[str]:
        try:
            import py7zr
        except ImportError:
            raise ArchiveError("py7zr package required for CB7 support") from None

        try:
            with py7zr.SevenZipFile(self._path, "r") as sz:
                return list(sz.getnames())
        except py7zr.Bad7zFile as exc:
            raise ArchiveError(f"Corrupt CB7 file: {exc}") from exc

    def _members_7z(self) -> list[ArchiveMember]:
        try:
            import py7zr
        except ImportError:
            raise ArchiveError("py7zr package required for CB7 support") from None

        try:
            with py7zr.SevenZipFile(self._path, "r") as archive:
                return [
                    ArchiveMember(
                        name=info.filename,
                        size=max(0, int(info.uncompressed or 0)),
                        compressed_size=(
                            max(0, int(info.compressed)) if info.compressed is not None else None
                        ),
                        is_regular_file=bool(info.is_file) and not bool(info.is_symlink),
                        is_link=bool(info.is_symlink),
                    )
                    for info in archive.list()
                ]
        except py7zr.Bad7zFile as exc:
            raise ArchiveError(f"Corrupt CB7 file: {exc}") from exc

    def _read_7z(self, name: str, *, max_bytes: int | None) -> bytes:
        try:
            import py7zr
        except ImportError:
            raise ArchiveError("py7zr package required for CB7 support") from None

        try:
            _validate_archive_member_name(name)
            with tempfile.TemporaryDirectory() as temp_dir:
                temp_root = Path(temp_dir)
                with py7zr.SevenZipFile(self._path, "r") as sz:
                    sz.extract(path=temp_root, targets=[name])
                extracted = (temp_root / Path(name)).resolve(strict=False)
                if not extracted.is_relative_to(temp_root.resolve()) or not extracted.is_file():
                    raise ArchiveError(f"File not found in archive: {name}")
                with extracted.open("rb") as member:
                    return _read_bounded(member, max_bytes)
        except py7zr.Bad7zFile as exc:
            raise ArchiveError(f"Corrupt CB7 file: {exc}") from exc

    # -- CBT (TAR) ----------------------------------------------------------

    def _list_tar(self) -> list[str]:
        try:
            with tarfile.open(self._path, "r:*") as archive:
                return [member.name for member in archive.getmembers()]
        except tarfile.TarError as exc:
            raise ArchiveError(f"Corrupt CBT file: {exc}") from exc

    def _members_tar(self) -> list[ArchiveMember]:
        try:
            with tarfile.open(self._path, "r:*") as archive:
                return [
                    ArchiveMember(
                        name=member.name,
                        size=max(0, member.size),
                        compressed_size=None,
                        is_regular_file=member.isfile(),
                        is_link=member.issym() or member.islnk(),
                    )
                    for member in archive.getmembers()
                ]
        except tarfile.TarError as exc:
            raise ArchiveError(f"Corrupt CBT file: {exc}") from exc

    def _read_tar(self, name: str, *, max_bytes: int | None) -> bytes:
        _validate_archive_member_name(name)
        try:
            with tarfile.open(self._path, "r:*") as archive:
                member = archive.getmember(name)
                if not member.isfile():
                    raise ArchiveError(f"File is not a regular archive member: {name}")
                extracted = archive.extractfile(member)
                if extracted is None:
                    raise ArchiveError(f"File not found in archive: {name}")
                return _read_bounded(extracted, max_bytes)
        except KeyError:
            raise ArchiveError(f"File not found in archive: {name}") from None
        except tarfile.TarError as exc:
            raise ArchiveError(f"Corrupt CBT file: {exc}") from exc


def _validate_archive_member_name(name: str) -> None:
    """Reject absolute and traversal archive member names before extraction."""
    normalized = name.replace("\\", "/")
    member = PurePosixPath(normalized)
    if member.is_absolute() or not member.parts or ".." in member.parts:
        raise ArchiveError("Unsafe archive member path")


def _read_bounded(member: object, max_bytes: int | None) -> bytes:
    """Read at most one byte beyond the configured member budget."""
    reader = getattr(member, "read", None)
    if not callable(reader):
        raise ArchiveError("Archive member could not be read")
    data = bytes(reader() if max_bytes is None else reader(max_bytes + 1))
    if max_bytes is not None and len(data) > max_bytes:
        raise ArchiveResourceLimitError("Archive member exceeds the configured size limit")
    return data


def inspect_archive_page_count(path: Path) -> int | None:
    """Count a stable reader manifest, never an XML value or a previous file."""
    from pullbox.config import get_settings
    from pullbox.core.page_sources import (
        PageSourceError,
        ReaderResourceLimits,
        detect_comic_format,
        open_page_source,
    )

    try:
        before = path.lstat()
        if not S_ISREG(before.st_mode):
            return None
        source = open_page_source(
            path,
            declared_format=detect_comic_format(path),
            limits=ReaderResourceLimits.from_settings(get_settings()),
        )
        after = path.lstat()
    except (OSError, PageSourceError, ArchiveError, ValueError):
        return None
    if not before.st_ino or not (
        before.st_dev == after.st_dev
        and before.st_ino == after.st_ino
        and before.st_size == after.st_size
        and before.st_mtime_ns == after.st_mtime_ns
        and before.st_ctime_ns == after.st_ctime_ns
    ):
        return None
    if len({page.name for page in source.pages}) != len(source.pages):
        return None
    return len(source.pages) or None


def count_archive_pages(entries: list[str]) -> int | None:
    """Count visible page images in an existing archive inventory."""
    from pullbox.core.page_sources import canonical_page_names

    return len(canonical_page_names(entries)) or None
