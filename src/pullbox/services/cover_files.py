"""Local library artwork. Only managed, unchanged cache entries can be replaced."""

from __future__ import annotations

import hashlib
import io
import os
import tempfile
from pathlib import Path

from PIL import Image

from pullbox.services.provider_artwork import MAX_ARTWORK_BYTES, MAX_ARTWORK_PIXELS

EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
_SOURCES = {
    "comic",
    "provider",
    "comicvine_api",
    "comicvine_local",
    "metron_api",
    "gcd_api_v2",
    "locg",
}
_MARKER = b"pullbox-cover-v1 "


def _receipt(path: Path) -> Path:
    return path.with_name(f".{path.name}.source")


def record_source(path: Path, data: bytes, source: str) -> None:
    # No provider URLs, request keys or library paths in the artwork cache.
    if source not in _SOURCES:
        return
    receipt = _receipt(path)
    try:
        if not safe_dir(path.parent):
            return
        state = fingerprint(receipt)
        if state != "missing" and (
            state == "protected"
            or not receipt.is_file()
            or receipt.stat().st_size > 128
            or not receipt.read_bytes().startswith(_MARKER)
        ):
            return
        digest = hashlib.sha256(data).hexdigest()
        _atomic(receipt, _MARKER + f"{source} {digest}".encode("ascii"), state)
    except (OSError, ValueError):
        # Provenance is optional. A missing or stale marker means unknown.
        return


def provenance(path: Path) -> str | None:
    """Return the source only for the recorded full-size image, never by filename."""
    receipt = _receipt(path)
    try:
        if (
            not safe_dir(path.parent)
            or fingerprint(receipt) in {"protected", "missing"}
            or not receipt.is_file()
            or receipt.stat().st_size > 128
            or not path.is_file()
            or fingerprint(path) == "protected"
        ):
            return None
        data = receipt.read_bytes()
        if not data.startswith(_MARKER):
            return None
        source, digest = data[len(_MARKER) :].decode("ascii").split(" ")
        if source in _SOURCES and hashlib.sha256(read(path)).hexdigest() == digest:
            return source
    except (OSError, ValueError):
        pass
    return None


def publish_provider_cover(pending: Path, destination: Path) -> None:
    """Legacy provider downloads are staged until the database check succeeds."""
    data = read(pending)
    pending.replace(destination)
    record_source(destination, data, "provider")


def fingerprint(path: Path) -> str:
    if path.is_symlink():
        return "protected"
    try:
        s = path.stat()
    except FileNotFoundError:
        return "missing"
    if not path.is_file() or s.st_nlink != 1:
        return "protected"
    return f"{s.st_dev}:{s.st_ino}:{s.st_mtime_ns}:{s.st_size}"


def safe_dir(path: Path) -> bool:
    return not any(p.is_symlink() or (p.exists() and not p.is_dir()) for p in (path, *path.parents))


def _decode(data: bytes) -> Image.Image:
    with Image.open(io.BytesIO(data), formats=("JPEG", "WEBP", "PNG")) as im:
        if im.width * im.height > MAX_ARTWORK_PIXELS:
            raise ValueError("Oversized cover")
        im.load()
        return im.convert("RGB")


def read(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_ARTWORK_BYTES:
        raise ValueError("Unsafe cover")
    with path.open("rb") as stream:
        data = stream.read(MAX_ARTWORK_BYTES + 1)
    if len(data) > MAX_ARTWORK_BYTES:
        raise ValueError("Oversized cover")
    return data


def _thumbnail_size(width: int, height: int) -> bool:
    return width <= 160 and height <= 240


def clean_jpeg(data: bytes, *, require_full_size: bool = False) -> bytes | None:
    try:
        if len(data) > MAX_ARTWORK_BYTES:
            return None
        with _decode(data) as image:
            if require_full_size and _thumbnail_size(*image.size):
                return None
            image.info.clear()
            buf = io.BytesIO()
            image.save(buf, "JPEG", quality=92)
            return buf.getvalue() if buf.tell() <= MAX_ARTWORK_BYTES else None
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def _size(data: bytes) -> tuple[int, int]:
    with _decode(data) as im:
        return im.size


def thumbnail_only(path: Path) -> bool:
    """Cheap header check; the repair planner revalidates ownership and pixels."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_ARTWORK_BYTES:
            return False
        with Image.open(path, formats=("JPEG",)) as image:
            return _thumbnail_size(*image.size)
    except (OSError, ValueError, Image.DecompressionBombError):
        return False


def preview_bytes(data: bytes, *, portrait: bool = False) -> bytes:
    with _decode(data) as image:
        image.thumbnail((96, 96) if portrait else (320, 480), Image.Resampling.LANCZOS)
        image.info.clear()
        buf = io.BytesIO()
        image.save(buf, "JPEG", quality=85)
        return buf.getvalue()


def _atomic(path: Path, content: bytes, expected: str) -> None:
    if not safe_dir(path.parent) or expected == "protected":
        raise ValueError("Unsafe artwork directory")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(content)
            out.close()
            if not safe_dir(path.parent) or fingerprint(path) != expected:
                raise ValueError("Artwork changed during download")
            if expected == "missing":
                os.link(tmp, path)
            else:
                tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def grid_status(source: Path, target: Path, *, portrait: bool) -> tuple[str, str]:
    """Inspect the derivative without generating it during preview."""
    try:
        if source.is_symlink() or not safe_dir(target.parent):
            return "Protected", "protected"
        state = fingerprint(target)
        if state == "protected":
            return "Protected", state
        if state != "missing" and target.stat().st_mtime_ns >= source.stat().st_mtime_ns:
            try:
                width, height = _size(read(target))
                if max(width, height) <= 96 if portrait else width <= 320 and height <= 480:
                    return "Ready", state
            except (OSError, ValueError, Image.DecompressionBombError):
                pass
        return "Rebuild thumbnail", state
    except OSError:
        return "Protected", "protected"


def rebuild_grid(source: Path, original: str, expected: str, *, portrait: bool) -> None:
    target = source.parent / "thumbnails" / source.name
    if (
        not safe_dir(source.parent)
        or original in {"protected", "missing"}
        or fingerprint(source) != original
    ):
        raise ValueError("Original artwork changed")
    data = preview_bytes(read(source), portrait=portrait)
    if fingerprint(source) != original:
        raise ValueError("Original artwork changed")
    _atomic(target, data, expected)


def grid_file(source: Path, folder: Path, stem: str, *, portrait: bool = False) -> Path:
    """Provide a local derivative on first use; fall back to original on read-only mounts."""
    target = folder / "thumbnails" / f"{stem}.jpg"
    try:
        reason, state = grid_status(source, target, portrait=portrait)
        if reason == "Protected":
            return source
        if reason == "Ready":
            return target
        _atomic(target, preview_bytes(read(source), portrait=portrait), state)
        return target
    except (OSError, ValueError, Image.DecompressionBombError):
        return source


def image_proof(path: Path, data: bytes) -> str:
    """Bind interrupted writes to both the exact cache location and the image bytes."""
    stamp = hashlib.sha256(os.fsencode(path) + b"\0")
    stamp.update(data)
    return stamp.hexdigest()


def _local_image(path: Path) -> tuple[str, str]:
    """Bind a reconnect to the exact local image, without claiming a bad file."""
    try:
        state = fingerprint(path)
        if state in {"protected", "missing"} or not safe_dir(path.parent):
            return "Protected", "protected"
        data = read(path)
        _size(data)
        if fingerprint(path) == state:
            return "Local cover", f"{state}:{image_proof(path, data)}"
    except (OSError, ValueError, Image.DecompressionBombError):
        pass
    return "Protected", "protected"


def audit(
    folder: Path,
    stem: str,
    manual: Path | None,
    legacy: Path | None,
    managed: bool,
    *,
    portrait: bool = False,
    legacy_stem: str | None = None,
    identify_duplicates: bool = False,
) -> tuple[str, str]:
    try:
        if not safe_dir(folder):
            return "Protected", "protected"
        for root, key in (
            (manual, "cover" if stem == "series" else stem),
            (legacy, legacy_stem or stem),
        ):
            if root:
                for suffix in EXTENSIONS:
                    local = root / f"{key}{suffix}"
                    if local.is_symlink() or local.exists():
                        # The serving routes prefer the active cache over legacy images.
                        # A valid legacy file cannot vouch for a different active file.
                        if root == legacy and any(
                            fingerprint(folder / f"{stem}{ext}") != "missing" for ext in EXTENSIONS
                        ):
                            return "Protected", "protected"
                        return _local_image(local)
        path = folder / f"{stem}.jpg"
        state = fingerprint(path)
        alternatives = [
            folder / f"{stem}{ext}"
            for ext in EXTENSIONS[1:]
            if fingerprint(folder / f"{stem}{ext}") != "missing"
        ]
        if state == "protected":
            return "Protected", "protected"
        if alternatives:
            if identify_duplicates and managed and state != "missing":
                try:
                    data = read(path)
                    width, height = _size(data)
                    if not _thumbnail_size(width, height) and all(
                        fingerprint(other) not in {"protected", "missing"} and read(other) == data
                        for other in alternatives
                    ):
                        return "Identical copies", "protected"
                except (ValueError, Image.DecompressionBombError):
                    pass
            return "Protected", "protected"
        if state == "missing":
            return "Missing", state
        if not managed:
            return _local_image(path)
        try:
            w, h = _size(read(path))
        except (OSError, ValueError, Image.DecompressionBombError):
            return "Damaged", state
        if portrait:
            return ("Damaged" if min(w, h) < 32 else "Ready"), state
        return ("Thumbnail only" if _thumbnail_size(w, h) else "Ready"), state
    except OSError:
        return "Protected", "protected"


def install(
    path: Path, data: bytes, expected: str, *, portrait: bool = False, source: str | None = None
) -> None:
    w, h = _size(data)
    if min(w, h) < 32 if portrait else _thumbnail_size(w, h):
        raise ValueError("Only a thumbnail was available")
    _atomic(path, data, expected)
    if source and not portrait:
        record_source(path, data, source)
    grid_file(path, path.parent, path.stem, portrait=portrait)


def search_cache_file(root: Path, provider: str, key: str) -> Path:
    digest = hashlib.sha256(f"{provider}:{key}".encode()).hexdigest()
    return root / "search-covers" / digest[:2] / (digest + ".jpg")


def search_hit(path: Path, now: float) -> bytes | None:
    try:
        if (
            not safe_dir(path.parent)
            or not path.exists()
            or not 0 <= now - path.stat().st_mtime < 30 * 86400
        ):
            return None
        data = read(path)
        if not data.startswith(b"\xff\xd8"):
            return None
        _size(data)
        return data
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def store_search(path: Path, data: bytes) -> None:
    try:
        _atomic(path, data, fingerprint(path))
        # Keep each hash bucket bounded even when searches continually change.
        entries = sorted(path.parent.glob("*.jpg"), key=lambda p: p.lstat().st_mtime_ns)
        for old in entries[:-32]:
            old.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass
