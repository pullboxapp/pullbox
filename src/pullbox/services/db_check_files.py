"""Read-only Database Check boundaries and exact, same-root relocations."""

from __future__ import annotations

import asyncio
import os
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from pullbox.core.exceptions import ConfigurationError, ValidationError
from pullbox.core.library_file_ownership import (
    build_file_identity_signature,
    build_managed_placement_signature,
)
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, LibraryRoot
from pullbox.models.series import Series
from pullbox.models.story_arc import StoryArc, StoryArcPlacement
from pullbox.services import db_check_continuity as continuity
from pullbox.services.file_variants import follow_verified_placement, placement
from pullbox.services.issue_file_service import resolve_configured_utility_trash_dir
from pullbox.services.library_mutation_coordination import (
    lock_file_mutation_admission,
    require_no_archive_publication,
)
from pullbox.services.naming_identity import naming_index, path_ids
from pullbox.services.rescan_checksums import digest_evidence
from pullbox.services.rescan_ownership import can_manage, governing_root, missing, policy
from pullbox.services.series_rescan import COMIC_EXTENSIONS
from pullbox.services.story_arc_sync_queue import register_arc_file_changes
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass
class Scope:
    root: dict[str, Any]
    folder: Path
    excluded: set[Path]
    placements: set[Path]

    def includes(self, path: Path) -> bool:
        return (
            path.is_relative_to(self.folder)
            and path not in self.placements
            and not any(p.startswith(".") for p in path.relative_to(self.folder).parts)
            and not any(path.is_relative_to(p) for p in self.excluded)
        )

    def safe(self, path: Path) -> bool:
        try:
            return (
                self.includes(path) and path.resolve(strict=False) == path and not path.is_symlink()
            )
        except (OSError, RuntimeError):
            return False

    def discover(self, known: set[str]) -> list[Path]:
        found = []

        def unavailable(error: OSError) -> None:
            raise ValidationError(
                "A library folder is unreadable. Check the mount before retrying."
            ) from error

        for parent, dirs, files in os.walk(self.folder, onerror=unavailable):
            base = Path(parent)
            dirs[:] = sorted(
                d for d in dirs if self.includes(base / d) and not (base / d).is_symlink()
            )
            for name in sorted(files):
                path = base / name
                if (
                    path.suffix.lower() in COMIC_EXTENSIONS
                    and str(path) not in known
                    and self.safe(path)
                    and path.is_file()
                ):
                    found.append(path)
        return found


async def scan_scope(db: AsyncSession, selected: str) -> Scope:
    roots = [policy(r) for r in await db.scalars(select(LibraryRoot))]
    try:
        folder = Path(selected)
        if (
            not selected
            or not folder.is_absolute()
            or folder.resolve(strict=True) != folder
            or not folder.is_dir()
        ):
            raise ValueError
        root = governing_root(folder, roots)
    except (ValueError, RuntimeError, OSError):
        raise ValidationError(
            "Select an available directory inside an enabled library root."
        ) from None
    excluded = {
        Path(r["path"]).resolve()
        for r in roots
        if Path(r["path"]).resolve().is_relative_to(folder) and r["id"] != root["id"]
    }
    placements = set(map(Path, await db.scalars(select(StoryArcPlacement.placement_path))))
    if trash := await resolve_configured_utility_trash_dir(db):
        excluded.add(trash.resolve())
    for snapshot in await db.scalars(select(StoryArc.policy_snapshot)):
        if (
            snapshot
            and snapshot.get("destination_root")
            and snapshot.get("mode") in {"copy", "symlink", "hardlink"}
        ):
            destination = Path(snapshot["destination_root"]).resolve()
            if (
                destination.is_relative_to(Path(root["path"]).resolve())
                and destination != Path(root["path"]).resolve()
            ):
                excluded.add(destination)
    scope = Scope(root, folder, excluded, placements)
    if not scope.includes(folder) or any(
        s.startswith(".") for s in folder.relative_to(Path(root["path"]).resolve()).parts
    ):
        raise ValidationError(
            "Select a library folder outside Trash, staging and Story Arc folders."
        )
    return scope


def proof(path: Path) -> dict[str, Any] | None:
    try:
        if path.is_file() and path.resolve(strict=True) == path:
            return dict(build_managed_placement_signature(path))
    except (OSError, RuntimeError, ConfigurationError):
        pass
    return None


async def plan_moves(
    db: AsyncSession,
    scope: Scope,
    files: list[LibraryFile],
    paths: list[Path],
    series: list[Series],
    possible_moves: set[int],
) -> dict[int, dict[str, Any]]:
    """Pair unique saved checksums only. Never split a folder move into delete and add."""
    missing_files = [
        f
        for f in files
        if f.issue_id
        and f.library_root_id == scope.root["id"]
        and scope.safe(Path(f.file_path))
        and missing(Path(f.file_path))
    ]
    if not missing_files or not paths:
        return {}
    digests, _ = await digest_evidence(db, files)
    counts = Counter(digests.values())
    sizes = {f.file_size for f in missing_files if digests[f.id]}
    candidates: dict[str, list[Path]] = defaultdict(list)
    unreadable_sizes = set()
    for path in paths:
        try:
            size = path.stat().st_size
            if size not in sizes:
                continue
        except OSError:
            possible_moves.update(f.id for f in missing_files)
            continue
        if signature := await asyncio.to_thread(proof, path):
            candidates[signature["content_digest"]].append(path)
        else:
            unreadable_sizes.add(size)
    possible_moves.update(
        f.id
        for f in missing_files
        if digests[f.id] in candidates or f.file_size in unreadable_sizes
    )
    owners = dict(
        (
            await db.execute(
                select(Issue.id, Issue.series_id).where(Issue.status == IssueStatus.OWNED)
            )
        ).all()
    )
    names = await naming_index(
        db,
        (path_ids(p) for options in candidates.values() for p in options),
        issue_ids=(f.issue_id for f in missing_files if f.issue_id),
        series_ids={owners[f.issue_id] for f in missing_files if f.issue_id in owners},
    )
    folders = Counter(s.path for s in series)
    by_series = {s.id: s for s in series}
    groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
    total = Counter(owners.get(f.issue_id or f.copy_issue_id or 0) for f in files)
    for f in missing_files:
        sha = digests[f.id]
        if not sha or counts[sha] != 1 or len(candidates[sha]) != 1:
            continue
        destination = candidates[sha][0]
        sid = owners.get(f.issue_id or 0)
        if not sid or sid not in by_series:
            continue
        if names.conflict(path_ids(destination), sid, f.issue_id):
            continue
        s = by_series[sid]
        if not s.path or s.library_root_id != scope.root["id"] or not scope.safe(Path(s.path)):
            continue
        old = Path(f.file_path)
        if old.parent != Path(s.path) or old.suffix.lower() != destination.suffix.lower():
            continue
        parent = destination.parent
        if parent != old.parent and (
            not missing(old.parent)
            or folders[old.parent.as_posix()] != 1
            or folders[str(parent)]
            or parent == scope.folder
        ):
            continue
        if f.storage_mode == LibraryFileStorageMode.MANAGED:
            if not can_manage(destination, str(parent), s.library_root_id, scope.root):
                continue
        elif not scope.root["reference"]:
            continue
        groups[sid].append(
            dict(
                id=f.id,
                old=f.file_path,
                new=str(destination),
                digest=sha,
                issue=f.issue_id,
                storage=f.storage_mode.value,
            )
        )
    proofs = await continuity.bindings(db, (m["issue"] for group in groups.values() for m in group))
    plans = {}
    for sid, items in groups.items():
        original = by_series[sid].path
        parents = {str(Path(a["new"]).parent) for a in items}
        if len(parents) != 1:
            continue
        target = parents.pop()
        if target != original and len(items) != total[sid]:
            continue
        plans[sid] = dict(
            repair_kind="verified_move",
            continuity=continuity.stamp(proofs, [m["issue"] for m in items]),
            current_path=original,
            target_path=target,
            root_id=scope.root["id"],
            files=sorted(items, key=lambda a: a["id"]),
        )
    targets = Counter(p["target_path"] for p in plans.values())
    return {
        sid: p
        for sid, p in plans.items()
        if targets[p["target_path"]] == 1 or p["target_path"] == p["current_path"]
    }


async def apply_moves(db: AsyncSession, scope: Scope, sid: int, plan: dict[str, Any]) -> bool:
    """Keep the original rows. Do not change any path until the whole group is verified."""
    proofs = {}
    for move in plan["files"]:
        path = Path(move["new"])
        current = await asyncio.to_thread(proof, path) if scope.safe(path) else None
        if not current or current["content_digest"] != move["digest"]:
            return False
        proofs[move["id"]] = current
    await lock_file_mutation_admission(db)
    await ensure_no_active_import_file_mutation(db)
    await require_no_archive_publication(
        db, *(Path(m[k]) for m in plan["files"] for k in ("old", "new")), include_descendants=False
    )
    if await scan_scope(db, str(scope.folder)) != scope:
        return False
    series = await db.get(Series, sid, populate_existing=True, with_for_update=True)
    if (
        not series
        or not series.path
        or series.path != plan["current_path"]
        or series.library_root_id != scope.root["id"]
    ):
        return False
    if series.path != plan["target_path"]:
        if (
            not missing(Path(series.path))
            or await db.scalar(
                select(Series.id)
                .where(Series.id != sid, Series.path.in_([series.path, plan["target_path"]]))
                .limit(1)
            )
            is not None
        ):
            return False
        if (
            await db.scalar(
                select(LibraryFile.id)
                .join(Issue, Issue.id == LibraryFile.copy_issue_id)
                .where(Issue.series_id == sid)
                .limit(1)
            )
            is not None
        ):
            return False
    files = list(
        await db.scalars(
            select(LibraryFile)
            .join(Issue, Issue.id == LibraryFile.issue_id)
            .where(Issue.series_id == sid, Issue.status == IssueStatus.OWNED)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    by_id = {f.id: f for f in files}
    if series.path != plan["target_path"] and len(files) != len(proofs):
        return False
    if "continuity" in plan:
        await continuity.require_current(
            db, [m["issue"] for m in plan["files"]], plan["continuity"]
        )
    digests, _ = await digest_evidence(db, files)
    busy = await db.scalar(
        select(ArchiveMetadataPublication.id)
        .where(ArchiveMetadataPublication.active_file_id.in_(list(proofs)))
        .limit(1)
    )
    if busy is not None:
        return False
    names = await naming_index(
        db,
        (path_ids(Path(m["new"])) for m in plan["files"]),
        series_ids=[sid],
        issue_ids=(m["issue"] for m in plan["files"]),
    )
    for move in plan["files"]:
        f = by_id.get(move["id"])
        path = Path(move["new"])
        if (
            not f
            or f.issue_id != move["issue"]
            or names.conflict(path_ids(path), sid, f.issue_id)
            or f.file_path != move["old"]
            or f.storage_mode.value != move["storage"]
            or f.library_root_id != scope.root["id"]
            or not missing(Path(f.file_path))
            or digests[f.id] != move["digest"]
            or not scope.safe(path)
            or (
                f.storage_mode == LibraryFileStorageMode.MANAGED
                and not can_manage(path, plan["target_path"], series.library_root_id, scope.root)
            )
            or await db.scalar(select(LibraryFile.id).where(LibraryFile.file_path == str(path)))
            is not None
        ):
            return False
        if any(proofs[f.id].get(k) != v for k, v in build_file_identity_signature(path).items()):
            return False
    changes = []
    series.path = plan["target_path"]
    for move in plan["files"]:
        f = by_id[move["id"]]
        previous = placement(f)
        changes.append((f, f.file_path, move["digest"]))
        f.file_path = move["new"]
        f.file_name = Path(f.file_path).name
        f.file_hash = move["digest"]
        f.source_signature = proofs[f.id]
        f.file_size = proofs[f.id]["size"]
        f.file_modified_at = datetime.fromtimestamp(proofs[f.id]["mtime_ns"] / 1e9, UTC)
        await follow_verified_placement(db, f, previous)
    await register_arc_file_changes(db, changes)
    return True
