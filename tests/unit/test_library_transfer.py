"""Unit tests for pullbox.core.library_transfer."""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING

from pullbox.core.library_transfer import copy_with_retries

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def test_copy_with_retries_without_metadata_skips_copymode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Copying with preserve_metadata=False must not call shutil.copymode/chmod."""
    src = tmp_path / "source.cbz"
    dst = tmp_path / "dest.cbz"
    src.write_bytes(b"comic-bytes")

    def _fail_copymode(_src: str, _dst: str, *, follow_symlinks: bool = True) -> None:
        raise PermissionError(1, "Operation not permitted", _dst)

    monkeypatch.setattr(shutil, "copymode", _fail_copymode)

    copy_with_retries(src, dst, preserve_metadata=False)

    assert dst.read_bytes() == b"comic-bytes"
