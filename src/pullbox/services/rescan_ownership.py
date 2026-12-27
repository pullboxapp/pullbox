"""Scope Rescan to the actual library root and preserve the ownership of known bytes."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pullbox.core.library_file_ownership import build_managed_placement_signature

if TYPE_CHECKING:
    from pullbox.models.library import LibraryRoot


def policy(root: LibraryRoot) -> dict[str, Any]:
    return {
        "id": root.id,
        "path": root.path,
        "enabled": root.enabled,
        "manage": root.allow_managed_writes,
        "reference": root.allow_referenced_registrations,
    }


def governing_root(path: Path, roots: list[dict[str, Any]]) -> dict[str, Any]:
    # Resolve ownership before testing permissions: a nested root is a boundary,
    # even when disabled or when its policy disallows references.
    matches = [(Path(r["path"]).resolve(), r) for r in roots]
    contained = [(len(base.parts), r) for base, r in matches if path.is_relative_to(base)]
    if not contained:
        raise ValueError("This path is outside enabled roots for library files.")
    depth = max(n for n, _ in contained)
    selected = [r for n, r in contained if n == depth]
    if len(selected) != 1:
        raise ValueError("This path matches multiple library roots. Check the root settings.")
    root = selected[0]
    if not root.get("enabled", True) or not (root.get("reference", True) or root.get("manage")):
        raise ValueError("The library root is disabled or disallows registration.")
    return root


def can_manage(path: Path, folder: str, root_id: int | None, root: dict[str, Any]) -> bool:
    """A verified file must also be a private, writable copy in this series folder."""
    if not root.get("manage") or root_id != root["id"] or not folder:
        return False
    try:
        base = Path(root["path"]).resolve(strict=True)
        parent = Path(folder)
        if (
            base == parent
            or not parent.is_relative_to(base)
            or not path.is_relative_to(parent)
            or path.resolve(strict=True) != path
        ):
            return False
        info = path.stat()
        return bool(
            info.st_nlink == 1
            and info.st_mode & 0o222
            and path.parent.stat().st_mode & 0o222
            and os.access(path, os.R_OK | os.W_OK)
            and os.access(path.parent, os.W_OK | os.X_OK)
        )
    except (OSError, RuntimeError):
        return False


def missing(path: Path) -> bool:
    """An unreadable file or dangling symlink isn't evidence of a move."""
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def content_proof(path: Path, signature: dict[str, int | str]) -> dict[str, int | str]:
    proof = build_managed_placement_signature(path)
    if any(proof[key] != value for key, value in signature.items()):
        raise ValueError("The comic changed during checksum verification. Rescan again.")
    return proof


def identify_move(records: list[dict[str, Any]], digest: str | int) -> dict[str, Any] | None:
    matches = [f for f in records if f.get("digest") == digest]
    if not matches:
        return None
    if len(matches) != 1 or not missing(Path(matches[0]["path"])):
        raise ValueError(
            "Another registration has this checksum. Review the copies through Import."
        )
    return matches[0]
