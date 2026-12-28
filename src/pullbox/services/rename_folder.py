"""Folder evidence for Mass Rename. Never use it as a library ownership checksum."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from typing import TYPE_CHECKING

from pullbox.core.exceptions import ValidationError

if TYPE_CHECKING:
    from pathlib import Path

_CHANGED = "The folder changed while being checked. Review it before renaming."


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _tree(path: Path, *, read_files: bool) -> tuple[str, str]:
    """Hash stable evidence for undo, and volatile evidence for the worker-to-move gap."""
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise ValidationError("This filesystem cannot safely verify folder contents.")
    durable = hashlib.sha256()
    current = hashlib.sha256()
    flags = os.O_RDONLY | os.O_NOFOLLOW
    root = path.lstat()
    if not stat.S_ISDIR(root.st_mode) or path.resolve(strict=True) != path:
        raise ValidationError(_CHANGED)

    def visit(fd: int, prefix: str, depth: int) -> None:
        if depth > 128:
            raise ValidationError("The folder is too deeply nested to verify.")
        names: list[str] = []
        with os.scandir(fd) as entries:
            for entry in entries:
                if len(names) >= 100_000:
                    raise ValidationError("The folder has too many entries to verify.")
                names.append(entry.name)
        for name in sorted(names):
            before = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if before.st_dev != root.st_dev:
                raise ValidationError("The folder contains another filesystem.")
            relative = prefix + name
            # Renaming a file and undoing it changes ctime and directory timestamps.
            # Only compare those within one operation, not between apply and undo.
            current.update(json.dumps((relative, _stamp(before))).encode())
            mode = before.st_mode
            durable.update(
                json.dumps((relative, before.st_dev, before.st_ino, stat.S_IFMT(mode))).encode()
            )
            if stat.S_ISDIR(mode):
                child = os.open(name, flags | os.O_DIRECTORY, dir_fd=fd)
                try:
                    if _stamp(os.fstat(child)) != _stamp(before):
                        raise ValidationError(_CHANGED)
                    visit(child, relative + "/", depth + 1)
                finally:
                    os.close(child)
            elif stat.S_ISLNK(mode):
                # A link is an entry, not permission to read its destination.
                durable.update(json.dumps(os.readlink(name, dir_fd=fd)).encode())
            elif stat.S_ISREG(mode):
                if read_files:
                    child = os.open(name, flags | os.O_NONBLOCK, dir_fd=fd)
                    with os.fdopen(child, "rb") as stream:
                        if _stamp(os.fstat(child)) != _stamp(before):
                            raise ValidationError(_CHANGED)
                        durable.update(hashlib.file_digest(stream, "sha256").digest())
            else:
                raise ValidationError("The folder contains an unsupported filesystem entry.")
            if _stamp(os.stat(name, dir_fd=fd, follow_symlinks=False)) != _stamp(before):
                raise ValidationError(_CHANGED)

    fd = os.open(path, flags | os.O_DIRECTORY)
    try:
        if _stamp(os.fstat(fd)) != _stamp(root):
            raise ValidationError(_CHANGED)
        current.update(json.dumps(_stamp(root)).encode())
        visit(fd, "", 0)
        if _stamp(path.lstat()) != _stamp(root):
            raise ValidationError(_CHANGED)
    finally:
        os.close(fd)
    return "v1:" + durable.hexdigest(), current.hexdigest()


def folder_evidence(path: Path) -> tuple[str, str]:
    return _tree(path, read_files=True)


def require_current_folder(path: Path, stamp: str) -> None:
    if _tree(path, read_files=False)[1] != stamp:
        raise ValidationError(_CHANGED)
