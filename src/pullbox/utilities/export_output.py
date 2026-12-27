"""Publish a complete export once and undo only a proven, unchanged output."""

from __future__ import annotations

import stat
import tempfile
from pathlib import Path
from typing import Any
from uuid import uuid4

from pullbox.core.file_publication import publish_file_without_overwrite
from pullbox.core.library_file_ownership import build_managed_placement_signature

_CHANGED = (
    "The export was changed, replaced or linked. Review the file before removing it manually."
)


def publish_export(stage: Path, folder: Path, timestamp: str, fmt: str) -> dict[str, Any]:
    signature = build_managed_placement_signature(stage)
    path = folder / f"pullbox_export_{timestamp}_{uuid4().hex}.{fmt}"
    publish_file_without_overwrite(stage, path)
    info = path.lstat()
    if (info.st_dev, info.st_ino) != (signature["device"], signature["inode"]):
        raise ValueError(_CHANGED)
    signature["resolved_path"] = str(path)
    return {"path": str(path), "signature": signature, "ctime_ns": info.st_ctime_ns}


def _matches_output(path: Path, signature: dict[str, Any]) -> bool:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return False
    # The private quarantine name is different, but the file must not be.
    return build_managed_placement_signature(path) == {**signature, "resolved_path": str(path)}


def undo_export(state: dict[str, Any]) -> bool:
    path = Path(state.get("path", ""))
    if not path.is_absolute():
        raise ValueError("The export path could not be verified.")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    signature = state.get("signature")
    if not isinstance(signature, dict):
        raise ValueError("This export has no ownership record. Review and remove it manually.")
    if (
        signature.get("resolved_path") != str(path)
        or path.resolve(strict=True) != path
        or state.get("ctime_ns") != info.st_ctime_ns
        or not _matches_output(path, signature)
    ):
        raise ValueError(_CHANGED)

    # Claim the directory entry before unlinking so a replacement racing the
    # verification cannot be deleted. Never recursively clean this directory.
    private = Path(tempfile.mkdtemp(dir=path.parent, prefix=".pullbox-undo-"))
    claimed = private / path.name
    try:
        publish_file_without_overwrite(path, claimed)
        try:
            if not _matches_output(claimed, signature):
                raise ValueError(_CHANGED)
            claimed.unlink()
        except Exception:
            try:
                publish_file_without_overwrite(claimed, path)
            except OSError as exc:
                raise ValueError(
                    f"Check {private.name} in the export folder. "
                    "The original name could not be restored."
                ) from exc
            raise
    finally:
        if not claimed.exists() and not claimed.is_symlink():
            private.rmdir()
    return True
