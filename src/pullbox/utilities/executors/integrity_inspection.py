"""Read-only library inspection. A reader failure alone is not proof of damage."""

import io
import stat
import zipfile
from pathlib import Path
from threading import Event

import structlog
from PIL import Image

from pullbox.config import get_settings
from pullbox.core.page_sources import (
    PageSource,
    PageSourceError,
    ReaderResourceLimits,
    open_page_source,
)
from pullbox.models.library import FileFormat
from pullbox.services.archive_metadata_binding import FileFingerprint
from pullbox.services.archive_metadata_publication import (
    ArchivePublicationError,
    _digest,
    _fingerprint,
)
from pullbox.utilities.executors.integrity_checks import IntegrityResult

logger = structlog.get_logger(__name__)


def _failure(status: str, reason: str) -> IntegrityResult:
    return IntegrityResult(status=status, errors=[reason])


def _zip_check(source: PageSource, deep: bool, limits: ReaderResourceLimits) -> IntegrityResult:
    # Keep a single open central directory, even on thousand-page collections.
    with zipfile.ZipFile(source.path) as archive:
        if archive.testzip() is not None:
            return _failure("corrupt", "An archive entry failed its CRC check.")
        if deep:
            for page in source.pages:
                with archive.open(page.name) as member:
                    data = member.read(limits.max_page_bytes + 1)
                if len(data) > limits.max_page_bytes:
                    return _failure("unable_to_verify", "A page exceeds the reader size limit.")
                with Image.open(io.BytesIO(data)) as image:
                    if image.width * image.height > limits.max_image_pixels:
                        return _failure("unable_to_verify", "A page exceeds the pixel limit.")
                    image.verify()
    return IntegrityResult("healthy", page_count=len(source.pages))


def _read(path: Path, deep: bool) -> IntegrityResult:
    limits = ReaderResourceLimits.from_settings(get_settings())
    try:
        source = open_page_source(
            path, declared_format=FileFormat(path.suffix[1:].lower()), limits=limits
        )
        if len({p.name for p in source.pages}) != len(source.pages):
            return _failure("unable_to_verify", "Duplicate page paths. Review the archive.")
        if source.format == FileFormat.CBZ:
            return _zip_check(source, deep, limits)
        if deep:
            for page in source.pages:
                source.read_page(page.index)
        return IntegrityResult("healthy", page_count=len(source.pages))
    except PageSourceError as exc:
        cause: BaseException | None = exc
        while cause is not None:
            if isinstance(cause, zipfile.BadZipFile):
                return _failure("corrupt", "Invalid ZIP archive. Check the original copy.")
            cause = cause.__cause__
        return _failure("unable_to_verify", str(exc))
    except zipfile.BadZipFile:
        return _failure("corrupt", "The ZIP archive failed validation.")
    except Exception:
        # Decoder dependencies, passwords and resource failures are not corruption.
        logger.warning("integrity_inspection_unavailable", path=str(path), exc_info=True)
        return _failure(
            "unable_to_verify", "Check the file permissions, format and reader support."
        )


def inspect(path: Path, deep: bool) -> tuple[IntegrityResult, FileFingerprint | None]:
    try:
        before = _fingerprint(path)
        if before is None:
            return _failure(
                "missing", "File not found. Check the mount or rescan the folder."
            ), None
        if not stat.S_ISREG(before[5]) or path.resolve() != path:
            return _failure("unable_to_verify", "Review this linked or non-regular file."), None
        result = _read(path, deep) if before[2] else _failure("corrupt", "Empty file (0 bytes).")
        if _fingerprint(path) != before:
            raise ArchivePublicationError("file_changed")
        if result.status in {"healthy", "corrupt"}:
            result.file_hash = _digest(path, before, Event())
        return result, before
    except ArchivePublicationError:
        return _failure(
            "changed", "File changed during inspection. Run Integrity Check again."
        ), None
    except (OSError, RuntimeError):
        logger.warning("integrity_file_unavailable", path=str(path), exc_info=True)
        return _failure("unable_to_verify", "Check file access and permissions."), None
