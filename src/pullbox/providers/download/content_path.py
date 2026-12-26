"""Narrow a torrent client's shared save directory to the reported job."""

from pathlib import PurePosixPath, PureWindowsPath


def torrent_content_path(directory: str | None, name: str | None) -> str | None:
    if not directory or not name or not name.strip() or name in {".", ".."}:
        return None
    if any(char in name for char in ("/", "\\", ":", "\0")):
        return None
    root = (
        PureWindowsPath(directory) if PureWindowsPath(directory).drive else PurePosixPath(directory)
    )
    return str(root / name) if root.is_absolute() and ".." not in root.parts else None
