"""Shared preflight and disk operations for managed library deletions."""

from __future__ import annotations

import asyncio
import stat
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING

from sqlalchemy import or_, select

from pullbox.core.exceptions import ConfigurationError, ValidationError
from pullbox.core.library_file_ownership import build_managed_placement_signature
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, LibraryRoot
from pullbox.models.series import Series
from pullbox.models.story_arc import StoryArcPlacement
from pullbox.services.deletion_folders import verified_folder
from pullbox.services.deletion_recovery import pending_deletion, reserve
from pullbox.services.file_variants import remember_cover_choices
from pullbox.services.library_mutation_coordination import (
    finish_short_mutation,
    lock_file_mutation_admission,
)
from pullbox.services.library_removal import RemovalPlan, prepare_removal, stage_removal
from pullbox.services.library_removal_files import library_digest
from pullbox.services.library_removal_workspaces import prune_workspaces
from pullbox.services.rescan_checksums import digest_evidence
from pullbox.services.series_delete_targets import trash_relative_path
from pullbox.services.story_arc_reacquisition import detach_arc_sources
from pullbox.services.story_arc_series_detachment import reserve_series_arc_work
from pullbox.utilities.settings import utility_trash_destination

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.deletion_preview import DeleteReview

_CHANGED = "The selected file changed during checksum verification. Review it before deleting."
_ARCHIVES = {".cbz", ".cbr", ".cb7", ".cbt", ".zip", ".rar", ".7z", ".tar", ".pdf", ".epub"}


@dataclass(frozen=True)
class VerifiedFile:
    path: Path
    issue_id: int | None
    root_id: int
    checksum: str | None
    stamp: tuple[int, ...] | None


def _stamp(path: Path) -> tuple[int, ...] | None:
    if not path.is_absolute() or path.parent.resolve() != path.parent:
        raise ValidationError(
            "Check the file location and remove any directory links before deleting."
        )
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValidationError(
            "Only regular managed files can be deleted. Check for symbolic links."
        )
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _verify(path: Path, expected: str | None, root: str) -> tuple[int, ...] | None:
    before = _stamp(path)
    if before is None:
        return None
    if not path.is_relative_to(Path(root).resolve()):
        raise ValidationError("The file is outside its registered library root.")
    if not expected:
        raise ValidationError(
            f"{path.name} has no verified checksum. Use Utilities > Reconcile metadata > "
            "Legacy file checksums before deleting it."
        )
    if (
        build_managed_placement_signature(path)["content_digest"] != expected
        or _stamp(path) != before
    ):
        raise ValidationError(
            f"{path.name}: checksum mismatch. Review the file before deleting it."
        )
    return before


async def verify_files(
    session: AsyncSession, files: Sequence[LibraryFile]
) -> dict[int, VerifiedFile]:
    """Hash all selected managed files before taking the short file-mutation lock."""
    managed = [f for f in files if f.storage_mode == LibraryFileStorageMode.MANAGED]
    if not managed:
        return {}
    roots = dict(
        (
            await session.execute(
                select(LibraryRoot.id, LibraryRoot.path).where(
                    LibraryRoot.id.in_({f.library_root_id for f in managed})
                )
            )
        )
        .tuples()
        .all()
    )
    digests, _ = await digest_evidence(session, managed)
    verified = {}
    for file in managed:
        path = Path(file.file_path)
        expected = digests[file.id]
        try:
            stamp = await asyncio.to_thread(_verify, path, expected, roots[file.library_root_id])
        except (OSError, ConfigurationError) as exc:
            raise ValidationError(
                f"Could not verify the checksum of {path.name}. Check the file and permissions."
            ) from exc
        verified[file.id] = VerifiedFile(path, file.issue_id, file.library_root_id, expected, stamp)
    return verified


async def _exclusive_folder(
    session: AsyncSession, folder: Path, files: set[int], series_id: int | None
) -> bool:
    """Never take a sibling edition, a reference, a nested root or an arc copy."""
    if series_id is not None and not await verified_folder(
        session, folder, series_id, inferred=False
    ):
        return False
    prefix = str(folder)
    if not await session.scalar(
        select(LibraryRoot.id)
        .where(LibraryRoot.path.in_([str(p) for p in folder.parents]))
        .limit(1)
    ):
        return False
    for column, exclusion in (
        (LibraryFile.file_path, LibraryFile.id.not_in(files)),
        (LibraryRoot.path, LibraryRoot.id.is_not(None)),
        (StoryArcPlacement.placement_path, StoryArcPlacement.id.is_not(None)),
        (Series.path, Series.id != series_id if series_id is not None else Series.id.is_(None)),
    ):
        if await session.scalar(
            select(column)
            .where(
                exclusion, or_(column == prefix, column.startswith(prefix + "/", autoescape=True))
            )
            .limit(1)
        ):
            return False
    return True


@dataclass
class FolderBlockers:
    staging: set[Path] = field(default_factory=set)
    unregistered: set[Path] = field(default_factory=set)


def _check_directory(folder: Path, managed: set[Path], blockers: FolderBlockers | None) -> bool:
    if (
        not folder.is_absolute()
        or folder.name in ("", "..")
        or folder.parent.resolve() != folder.parent
    ):
        raise ValidationError("The selected folder is not a safe library location.")
    if folder.is_symlink():
        return True
    if not stat.S_ISDIR(folder.lstat().st_mode):
        raise ValidationError("The selected folder is no longer a directory.")

    def fail(error: OSError) -> None:
        raise error

    safe = True
    for base, directories, names in folder.walk(on_error=fail):
        if base.name.startswith(".pullbox-metadata-stage-"):
            # Even an empty workspace may belong to an in-flight publication.
            if blockers is None:
                return False
            blockers.staging.add(base / "metadata.cbz" if "metadata.cbz" in names else base)
            safe = False
            directories.clear()
            continue
        if any((base / name).is_mount() for name in directories):
            return False
        for name in names:
            path = base / name
            if path.suffix.lower() in _ARCHIVES and path not in managed:
                if blockers is None:
                    return False
                blockers.unregistered.add(path)
                safe = False
    return safe


def selected_folders(
    folders: list[Path],
    paths: set[Path],
    trash: Path | None,
    blockers: FolderBlockers | None = None,
) -> list[Path]:
    """Use the same protected-folder and nested-target rules for preview and staging."""
    selected: list[Path] = []
    for folder in sorted(folders, key=lambda p: (len(p.parts), p)):
        if any(folder.is_relative_to(parent) for parent in selected):
            continue
        if trash and trash.is_relative_to(folder):
            continue
        if _check_directory(folder, paths, blockers):
            selected.append(folder)
    return selected


def _targets(
    proofs: list[VerifiedFile],
    folders: list[Path],
    roots: dict[int, LibraryRoot],
    trash: Path | None,
) -> list[RemovalPlan]:
    paths = {p.path: p for p in proofs if p.stamp is not None}
    plans: list[RemovalPlan] = []
    try:
        selected = selected_folders(folders, set(paths), trash)
        for proof in proofs:
            if _stamp(proof.path) != proof.stamp:
                raise ValidationError(_CHANGED)
        for target in [*selected, *sorted(paths)]:
            if target in paths and any(target.is_relative_to(parent) for parent in selected):
                continue
            if target in paths:
                root = roots[paths[target].root_id]
                digest = paths[target].checksum
            else:
                root = max(
                    (r for r in roots.values() if Path(r.path) in target.parents),
                    key=lambda r: len(Path(r.path).parts),
                )
                digest = library_digest(target, Event())
            if not digest:
                raise ValidationError(_CHANGED)
            destination = None
            if trash is not None:
                destination = utility_trash_destination(
                    target, trash, relative_path=trash_relative_path(target, root)
                )
            plans.append(
                prepare_removal(
                    target,
                    root_id=root.id,
                    root_path=Path(root.path),
                    disposition="trash" if trash else "delete",
                    trash_path=destination,
                    library_digest=digest,
                )
            )
        return plans
    except BaseException:
        for plan in plans:
            prune_workspaces(plan)
        raise


async def _require_no_additional_copies(session: AsyncSession, issue_ids: list[int]) -> None:
    if issue_ids and await session.scalar(
        select(LibraryFile.id).where(LibraryFile.copy_issue_id.in_(issue_ids)).limit(1)
    ):
        raise ValidationError(
            "Unlink the additional digital copies before removing the primary file."
        )


async def dispose_files(
    session: AsyncSession,
    files: Sequence[LibraryFile],
    *,
    trash: Path | None,
    folders: Sequence[Path] = (),
    series_folders: dict[int, tuple[Path, ...]] | None = None,
    verified: dict[int, VerifiedFile] | None = None,
    before_detach: Callable[[], Awaitable[None]] | None = None,
    review: DeleteReview | None = None,
) -> dict[Path, Path | None]:
    """Reserve the entire selection before the first rename, including bulk requests."""
    if verified is None:
        verified = await verify_files(session, files)
    ids = {f.id for f in files if f.storage_mode == LibraryFileStorageMode.MANAGED}
    if ids != set(verified):
        raise ValidationError(_CHANGED)
    issue_ids = [f.issue_id for f in files if f.issue_id is not None]
    if series_folders is None:
        await _require_no_additional_copies(session, issue_ids)
    owners: dict[Path, int | None] = {p: None for p in folders}
    for sid, candidates in (series_folders or {}).items():
        for folder in candidates:
            owners[folder] = sid
    exclusive = [
        folder
        for folder, sid in owners.items()
        if await _exclusive_folder(session, folder, ids, sid)
    ]
    roots = {root.id: root for root in await session.scalars(select(LibraryRoot))}
    proofs = list(verified.values())
    pending = pending_deletion(session)
    pending.unfinished += 1
    pending.file_ids.update(ids)

    async def prepare() -> list[RemovalPlan]:
        plans = await asyncio.to_thread(_targets, proofs, exclusive, roots, trash)
        await reserve(session, plans)
        return plans

    try:
        plans = await finish_short_mutation(asyncio.create_task(prepare()))
        await lock_file_mutation_admission(session)
        if series_folders is not None:
            await reserve_series_arc_work(session, list(series_folders))
            linked = set(
                await session.scalars(
                    select(LibraryFile.id)
                    .join(Issue, LibraryFile.issue_id == Issue.id)
                    .where(Issue.series_id.in_(series_folders.keys()))
                )
            )
            if linked != {file.id for file in files}:
                raise ValidationError(_CHANGED)
        else:
            await _require_no_additional_copies(session, issue_ids)
        await _recheck_files(session, verified)
        if review is not None:
            try:
                await review.recheck(session, plans, trash=trash)
            except ValidationError:
                pending.rejected.update(plan.operation_id for plan in plans)
                raise
        if before_detach:
            await before_detach()
        if series_folders is None:
            await detach_arc_sources(session, [file.id for file in files], verified)
            await remember_cover_choices(
                session,
                {
                    fid: proof.checksum
                    for fid, proof in verified.items()
                    if proof.stamp and proof.checksum
                },
            )
        for plan in plans:
            if plan.source in owners and not await _exclusive_folder(
                session, plan.source, ids, owners[plan.source]
            ):
                raise ValidationError("The folder is now shared. Review the selection again.")
            await stage_removal(session, plan.operation_id)
    except (OSError, ValueError) as exc:
        action = "move to Trash" if trash is not None else "delete"
        raise ValidationError(
            f"Could not {action}. Check the file and folder permissions before retrying."
        ) from exc
    pending.unfinished -= 1
    return {plan.source: plan.trash_path for plan in plans}


async def _recheck_files(session: AsyncSession, verified: dict[int, VerifiedFile]) -> None:
    ids = set(verified)
    if ids:
        current = (
            await session.scalars(
                select(LibraryFile)
                .where(LibraryFile.id.in_(ids))
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).all()
        digests, _ = await digest_evidence(session, current)
        if len(current) != len(ids):
            raise ValidationError(_CHANGED)
        for file in current:
            proof = verified[file.id]
            if (
                file.storage_mode != LibraryFileStorageMode.MANAGED
                or file.file_path != str(proof.path)
                or file.issue_id != proof.issue_id
                or file.library_root_id != proof.root_id
                or digests[file.id] != proof.checksum
            ):
                raise ValidationError(_CHANGED)

    for proof in verified.values():
        if _stamp(proof.path) != proof.stamp:
            raise ValidationError(_CHANGED)
