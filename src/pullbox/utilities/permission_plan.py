"""Read-only, catalog-backed planning for the Library Permissions utility."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import or_, select

from pullbox.config import get_settings
from pullbox.core.config_resolver import get_application_secret
from pullbox.core.exceptions import ValidationError
from pullbox.core.library_permissions import format_mode, parse_permission_mode
from pullbox.models.config import SystemConfig
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, LibraryRoot
from pullbox.models.story_arc import (
    StoryArcPlacement,
    StoryArcPlacementMode,
    StoryArcPlacementOwnership,
    StoryArcPlacementState,
)
from pullbox.utilities.settings import resolve_utility_directory

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement
    from sqlalchemy.ext.asyncio import AsyncSession

STALE = "The permission preview has changed or expired. Update the preview and review it again."
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".webp", ".png", ".gif", ".avif"}


@dataclass(frozen=True)
class PermissionScope:
    roots: dict[int, Path]
    aliases: dict[Path, Path]
    blocked: set[Path]
    protected: set[Path]
    covers: set[Path]
    targets: dict[Path, str]

    def canonical(self, path: Path) -> Path:
        for alias, real in self.aliases.items():
            if path.is_relative_to(alias):
                return real / path.relative_to(alias)
        return path

    def allowed(self, path: Path) -> bool:
        return (
            path.is_absolute()
            and ".." not in path.parts
            and not any(
                p.startswith((".pullbox-", ".trash")) or p.endswith(".pullbox-replace")
                for p in path.parts
            )
            and any(path.is_relative_to(root) for root in self.roots.values())
            and not any(path.is_relative_to(root) for root in self.blocked)
            and path not in self.protected
        )

    def selections(self, config: dict[str, Any]) -> list[Path]:
        scope = config.get("scope", "library")
        if scope == "library":
            return list(self.roots.values())
        if scope == "root":
            key = str(config.get("library_root_id"))
            for root_id, root in self.roots.items():
                if str(root_id) == key:
                    return [root]
            raise ValueError(f"Library root not found: {key}")
        raw = [config["selected_path"]] if scope == "folder" else config["file_paths"]
        result = []
        for name in raw:
            path = self.canonical(Path(name))
            if ".." in path.parts or not any(
                path.is_relative_to(root) for root in self.roots.values()
            ):
                raise ValueError("Selected path is outside enabled library roots.")
            if path.resolve(strict=False) != path:
                raise ValueError("Choose the original file or folder instead of a symlink.")
            if scope == "folder" and not path.is_dir():
                raise ValueError("Choose an existing folder.")
            result.append(path)
        return result


async def load_permission_scope(
    session: AsyncSession, *, target: Path | None = None, is_file: bool = False
) -> PermissionScope:
    roots = (
        await session.execute(
            select(
                LibraryRoot.id,
                LibraryRoot.path,
                LibraryRoot.enabled,
                LibraryRoot.allow_managed_writes,
            )
        )
    ).all()
    settings = dict(
        (
            await session.execute(
                select(SystemConfig.key, SystemConfig.value).where(
                    SystemConfig.key.in_(("utility_trash_folder", "comics_directory"))
                )
            )
        ).all()
    )
    files = select(
        LibraryFile.id, LibraryFile.file_path, LibraryFile.storage_mode, LibraryFile.library_root_id
    )
    arcs = select(
        StoryArcPlacement.id,
        StoryArcPlacement.placement_path,
        StoryArcPlacement.mode,
        StoryArcPlacement.ownership,
        StoryArcPlacement.state,
        StoryArcPlacement.library_root_id,
    )
    aliases = await asyncio.to_thread(_root_aliases, roots)
    if target is not None:
        # Normal files use indexed equality. Directories and sidecars also need
        # descendant registrations, including those under a configured root alias.
        names = {target}
        names.update(
            alias / target.relative_to(real)
            for alias, real in aliases.items()
            if target.is_relative_to(real)
        )
        paths = [str(p) for p in names]
        file_filter: ColumnElement[bool] = LibraryFile.file_path.in_(paths)
        arc_filter: ColumnElement[bool] = StoryArcPlacement.placement_path.in_(paths)
        if not is_file or target.name == "series.json":
            for p in names:
                prefix = str(p.parent if p.name == "series.json" else p) + os.sep
                file_filter = or_(
                    file_filter, LibraryFile.file_path.startswith(prefix, autoescape=True)
                )
                arc_filter = or_(
                    arc_filter, StoryArcPlacement.placement_path.startswith(prefix, autoescape=True)
                )
        files = files.where(file_filter)
        arcs = arcs.where(arc_filter)
    return await asyncio.to_thread(
        _inventory,
        roots,
        settings,
        (await session.execute(files)).all(),
        (await session.execute(arcs)).all(),
        aliases,
    )


def _root_aliases(roots: Any) -> dict[Path, Path]:
    return {
        Path(path): Path(path).resolve()
        for _, path, _, _ in sorted(roots, key=lambda r: -len(r[1]))
    }


def _inventory(
    roots: Any,
    settings: dict[str, str],
    files: Any,
    arcs: Any,
    aliases: dict[Path, Path] | None = None,
) -> PermissionScope:
    runtime = get_settings()
    if aliases is None:
        aliases = _root_aliases(roots)
    trash = resolve_utility_directory(
        settings.get("utility_trash_folder", ""),
        runtime.library_root,
        ".trash",
        library_root=runtime.library_root,
        data_dir=runtime.data_dir,
    )
    writable = {
        key: aliases[Path(path)] for key, path, enabled, writes in roots if enabled and writes
    }
    blocked = {
        aliases[Path(path)] for _, path, enabled, writes in roots if not enabled or not writes
    }
    blocked.add(trash.resolve())
    covers = {runtime.covers_dir, *(root / ".covers" for root in writable.values())}
    if settings.get("comics_directory"):
        covers.add(Path(settings["comics_directory"]) / ".covers")
    scope = PermissionScope(writable, aliases, blocked, set(aliases.values()), set(), {})
    scope.covers.update(scope.canonical(p) for p in covers)
    for entry in blocked:
        scope.protected.update(entry.parents)
    for key, raw, mode, root_id in files:
        path = scope.canonical(Path(raw))
        if (
            mode != LibraryFileStorageMode.MANAGED
            or root_id not in writable
            or not path.is_relative_to(writable[root_id])
        ):
            scope.protected.update((path, *path.parents))
            continue
        if not scope.allowed(path) or any(path.is_relative_to(c) for c in scope.covers):
            continue
        scope.targets[path] = f"comic:{root_id}:{key}"
        if path.parent not in aliases.values():
            scope.targets[path.parent] = "series"
            scope.targets[path.parent / "series.json"] = "sidecar"
    for key, raw, mode, owner, state, root_id in arcs:
        path = scope.canonical(Path(raw))
        if (
            mode == StoryArcPlacementMode.COPY
            and owner == StoryArcPlacementOwnership.MANAGED
            and state == StoryArcPlacementState.CURRENT
            and path not in scope.targets
            and (
                root_id is None or (root_id in writable and path.is_relative_to(writable[root_id]))
            )
        ):
            scope.targets[path] = f"arc:{root_id}:{key}"
        else:
            scope.protected.update((path, *path.parents))
    return scope


def _is_art(path: Path, scope: PermissionScope) -> bool:
    for base in scope.covers:
        if path == base or not path.is_relative_to(base):
            continue
        if any(part.startswith(".") for part in path.relative_to(base).parts[:-1]):
            continue
        if path.name.startswith("."):
            return path.suffix == ".source" and Path(path.stem).suffix.lower() in _IMAGE_SUFFIXES
        return path.suffix.lower() in _IMAGE_SUFFIXES
    return False


def target_owner(scope: PermissionScope, path: Path, config: dict[str, Any]) -> str | None:
    if not scope.allowed(path):
        return None
    owner = scope.targets.get(path)
    if owner and owner.startswith("arc:") and not config.get("include_arc_copies"):
        return None
    if not owner and config.get("include_artwork") and _is_art(path, scope):
        return "artwork"
    return owner


def fingerprint(st: os.stat_result) -> list[int]:
    return [
        st.st_dev,
        st.st_ino,
        st.st_mode,
        st.st_nlink,
        st.st_size,
        st.st_mtime_ns,
        st.st_ctime_ns,
        st.st_uid,
        st.st_gid,
    ]


def plan_items(config: dict[str, Any], scope: PermissionScope) -> list[dict[str, Any]]:
    selected = scope.selections(config)
    candidates = set(scope.targets)
    if config.get("include_artwork") and config.get("include_files", True):
        for base in scope.covers:
            if not scope.allowed(base) or base.resolve() != base:
                continue
            for directory, children, names in os.walk(base, followlinks=False):
                children[:] = [
                    d
                    for d in children
                    if not d.startswith(".") and scope.allowed(Path(directory) / d)
                ]
                candidates.update(Path(directory) / n for n in names)
    result = []
    for path in sorted(candidates):
        if not any(path.is_relative_to(root) for root in selected):
            continue
        owner = target_owner(scope, path, config)
        if not owner:
            continue
        is_dir = owner == "series"
        if not config.get("include_folders" if is_dir else "include_files", True):
            continue
        try:
            if path.resolve() != path:
                continue
            st = path.lstat()
        except (OSError, RuntimeError):
            continue
        if is_dir and not stat.S_ISDIR(st.st_mode):
            continue
        if not is_dir and (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1):
            continue
        if stat.S_IMODE(st.st_mode) & 0o7000:
            continue
        requested = parse_permission_mode(
            str(config.get("folder_mode", "755") if is_dir else config.get("file_mode", "644")),
            target_kind="folder" if is_dir else "file",
        )
        result.append(
            dict(
                file_path=str(path),
                owner=owner,
                identity=fingerprint(st),
                previous_mode=format_mode(st.st_mode),
                requested_mode=format_mode(requested),
                target_kind="folder" if is_dir else "file",
            )
        )
    return result


def _snapshot(config: dict[str, Any], items: list[dict[str, Any]]) -> str:
    options = {
        k: config.get(k, default)
        for k, default in (
            ("scope", "library"),
            ("library_root_id", None),
            ("selected_path", None),
            ("file_paths", []),
            ("include_folders", True),
            ("include_files", True),
            ("include_artwork", False),
            ("include_arc_copies", False),
            ("folder_mode", "755"),
            ("file_mode", "644"),
        )
    }
    return hashlib.sha256(json.dumps([options, items], sort_keys=True).encode()).hexdigest()


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="library-permissions-v1")


def preview_token(
    config: dict[str, Any], items: list[dict[str, Any]], previous: str | None = None
) -> str:
    digest = _snapshot(config, items)
    if previous is None:
        return str(_signer().dumps(digest))
    try:
        reviewed = _signer().loads(previous, max_age=1800)
    except BadSignature as exc:
        raise ValidationError(STALE) from exc
    if reviewed != digest:
        raise ValidationError(STALE)
    return previous


async def approved_changes(session: AsyncSession, config: dict[str, Any]) -> list[dict[str, Any]]:
    token = config.get("preview_token")
    if (
        config.get("confirm_apply") is not True
        or "items" in config
        or not isinstance(token, str)
        or not 0 < len(token) <= 512
    ):
        raise ValidationError(STALE)
    try:
        items = await asyncio.to_thread(plan_items, config, await load_permission_scope(session))
    except (TypeError, ValueError, OSError, RuntimeError) as exc:
        raise ValidationError(STALE) from exc
    preview_token(config, items, token)
    changes = [
        dict(i, operation="permission_apply")
        for i in items
        if i["previous_mode"] != i["requested_mode"]
    ]
    if not changes:
        raise ValidationError("No permissions need changing. Update the preview.")
    return changes
