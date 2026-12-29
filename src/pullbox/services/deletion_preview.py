"""Short-lived, operator-bound approvals for library deletion. Never stage during preview."""

from __future__ import annotations

import asyncio
import hashlib
import json
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from itsdangerous import BadSignature, URLSafeTimedSerializer
from pydantic import BaseModel, Field
from sqlalchemy import or_, select

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.exceptions import ValidationError
from pullbox.models.download import DownloadHistory
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.issue_variant import LibraryFileVariant
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, LibraryRoot
from pullbox.models.series import Series
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcLifecycle,
    StoryArcPlacement,
    StoryArcResolutionState,
)
from pullbox.services.archive_metadata_publication import _fingerprint
from pullbox.services.issue_file_service import resolve_configured_utility_trash_dir
from pullbox.services.library_disposal import FolderBlockers, _exclusive_folder, selected_folders
from pullbox.services.library_mutation_coordination import (
    lock_file_mutation_admission,
    require_no_archive_publication,
)
from pullbox.services.rescan_checksums import digest_evidence
from pullbox.services.series_service import CANCELLABLE_DOWNLOAD_STATES, SeriesService
from pullbox.services.story_arc_series_detachment import reserve_series_arc_work

if TYPE_CHECKING:
    from sqlalchemy import Select
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.library_removal import RemovalPlan


_CHANGED = "The deletion selection changed. Close this dialog and review it again."


class DeletePreview(BaseModel):
    tokens: dict[str, str] = Field(default_factory=dict)
    titles: list[str] = Field(default_factory=list)
    issue_count: int = 0
    monitored_issue_count: int = 0
    chapter_count: int = 0
    active_download_count: int = 0
    cover_selection_count: int = 0
    trash_enabled: bool = False
    next_status: str | None = None
    managed_file_count: int = 0
    referenced_file_count: int = 0
    files: list[str] = Field(default_factory=list)
    references: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    unverified: list[str] = Field(default_factory=list)
    outside_files: list[str] = Field(default_factory=list)
    folders: list[str] = Field(default_factory=list)
    protected_folders: list[str] = Field(default_factory=list)
    staging_files: list[str] = Field(default_factory=list)
    reserved_staging_files: list[str] = Field(default_factory=list)
    unregistered_files: list[str] = Field(default_factory=list)
    other_files: list[str] = Field(default_factory=list)


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="library-deletion-v1")


def _digest(data: object) -> str:
    return hashlib.sha256(json.dumps(data, default=str, separators=(",", ":")).encode()).hexdigest()


def _contents(folder: Path, managed: set[Path], preview: DeletePreview) -> str:
    # Bind every descendant, not only the directory mtime. Actual payload hashes
    # are still verified by the disposal journal before anything is removed.
    digest = hashlib.sha256()

    def visit(path: Path, depth: int) -> None:
        stamp = _fingerprint(path)
        if stamp is None or depth > 128:
            raise ValidationError(_CHANGED)
        digest.update(_digest((path, stamp)).encode())
        if stat.S_ISDIR(stamp[5]):
            for child in sorted(path.iterdir()):
                visit(child, depth + 1)
        elif depth and path not in managed:
            preview.other_files.append(str(path))

    visit(folder, 0)
    return digest.hexdigest()


def _inspect(
    files: list[LibraryFile],
    digests: dict[int, str | None],
    folders: dict[Path, int | None],
    eligible: list[Path],
    trash: Path | None,
    preview: DeletePreview,
    series_paths: dict[int, str | None],
    owners: dict[int, int],
) -> tuple[str, str]:
    evidence = []
    managed = set()
    for file in files:
        path = Path(file.file_path)
        stamp = _fingerprint(path)
        expected = digests.get(file.id)
        evidence.append(
            (
                file.id,
                file.created_at,
                file.issue_id,
                file.copy_issue_id,
                file.library_root_id,
                file.storage_mode,
                file.match_confidence,
                file.naming_snapshot,
                path,
                stamp,
                expected,
            )
        )
        if file.storage_mode == LibraryFileStorageMode.REFERENCED:
            preview.references.append(str(path))
        elif not stamp:
            preview.missing.append(str(path))
        else:
            managed.add(path)
            preview.files.append(str(path))
            if not expected:
                preview.unverified.append(str(path))
            parent = series_paths.get(owners.get(file.issue_id or 0, 0))
            if parent and not path.is_relative_to(parent):
                preview.outside_files.append(str(path))
    preview.managed_file_count = len(preview.files)
    preview.referenced_file_count = len(preview.references)
    blockers = FolderBlockers()
    selected = selected_folders(eligible, managed, trash, blockers)
    preview.staging_files = sorted(map(str, blockers.staging))
    preview.unregistered_files = sorted(map(str, blockers.unregistered))
    preview.folders = list(map(str, selected))
    preview.protected_folders = sorted(
        str(p) for p in folders if not any(p.is_relative_to(f) for f in selected)
    )
    content = [(p, _contents(p, managed, preview)) for p in selected]
    protected = [(p, _fingerprint(p)) for p in sorted(blockers.staging | blockers.unregistered)]
    return _digest(evidence), _digest((sorted(folders.items()), content, protected))


async def _relationship_signature(
    db: AsyncSession,
    view: DeletePreview,
    issue_ids: Select[int],
    selected_files: Select[int],
    *,
    removing_series: bool,
    monitored: set[int],
) -> str:
    """Capture linked decisions without exposing client or provider identifiers."""
    chapters = (
        await db.execute(
            select(
                IssueStoryArc.id,
                IssueStoryArc.issue_id,
                IssueStoryArc.story_arc_id,
                IssueStoryArc.resolution_state,
                StoryArc.lifecycle,
                StoryArc.monitored,
            )
            .join(StoryArc, StoryArc.id == IssueStoryArc.story_arc_id)
            .where(IssueStoryArc.issue_id.in_(issue_ids))
            .order_by(IssueStoryArc.id)
        )
    ).all()
    view.chapter_count = len(chapters)
    monitored.update(
        row.issue_id
        for row in chapters
        if row.monitored
        and row.lifecycle == StoryArcLifecycle.ACTIVE
        and row.resolution_state == StoryArcResolutionState.RESOLVED
    )
    view.monitored_issue_count = len(monitored)
    decisions = (
        await db.execute(
            select(
                LibraryFileVariant.library_file_id,
                LibraryFileVariant.variant_id,
                LibraryFileVariant.revision,
                LibraryFileVariant.placement,
            )
            .where(LibraryFileVariant.library_file_id.in_(selected_files))
            .order_by(LibraryFileVariant.library_file_id)
        )
    ).all()
    view.cover_selection_count = sum(row.variant_id is not None for row in decisions)
    p = StoryArcPlacement
    placements = (
        await db.execute(
            select(
                p.id,
                p.library_file_id,
                p.issue_story_arc_id,
                p.placement_path,
                p.mode,
                p.ownership,
                p.operation_token,
            )
            .where(
                or_(
                    p.library_file_id.in_(selected_files),
                    p.issue_story_arc_id.in_(
                        select(IssueStoryArc.id).where(IssueStoryArc.issue_id.in_(issue_ids))
                    ),
                )
            )
            .order_by(p.id)
        )
    ).all()
    downloads = (
        (
            await db.execute(
                select(
                    DownloadHistory.id,
                    DownloadHistory.issue_id,
                    DownloadHistory.state,
                    DownloadHistory.download_client_config_id,
                    DownloadHistory.download_client,
                    DownloadHistory.external_id,
                )
                .where(DownloadHistory.issue_id.in_(issue_ids))
                .order_by(DownloadHistory.id)
            )
        ).all()
        if removing_series
        else []
    )
    view.active_download_count = sum(row.state in CANCELLABLE_DOWNLOAD_STATES for row in downloads)
    return _digest(
        [list(map(tuple, rows)) for rows in (chapters, decisions, placements, downloads)]
    )


@dataclass(frozen=True)
class DeleteScope:
    series_ids: tuple[int, ...] = ()
    issue_id: int | None = None
    browser_path: Path | None = None
    browser_kind: str | None = None

    @classmethod
    def series(cls, ids: list[int]) -> DeleteScope:
        return cls(series_ids=tuple(sorted(set(ids))))

    async def _snapshot(
        self, db: AsyncSession, actor: int, *, include_folders: bool = True
    ) -> tuple[DeletePreview, str, str, Path | None]:
        trash = await resolve_configured_utility_trash_dir(db)
        view = DeletePreview(trash_enabled=trash is not None)
        f = LibraryFile
        i = Issue
        path = self.browser_path
        if self.series_ids:
            issue_ids = select(i.id).where(i.series_id.in_(self.series_ids))
            where = or_(f.issue_id.in_(issue_ids), f.copy_issue_id.in_(issue_ids))
        elif self.issue_id is not None:
            where = f.issue_id == self.issue_id
            issue_ids = select(i.id).where(i.id == self.issue_id)
        elif path is not None:
            where = f.file_path == str(path)
            if self.browser_kind == "folder":
                where = or_(where, f.file_path.startswith(str(path) + "/", autoescape=True))
            issue_ids = select(i.id).join(f, f.issue_id == i.id).where(where)
        else:
            raise ValidationError(_CHANGED)
        files = list(
            await db.scalars(
                select(f).where(where).order_by(f.id).execution_options(populate_existing=True)
            )
        )
        if self.issue_id is not None and len(files) != 1:
            raise ValidationError(
                "The issue file is no longer available. Refresh and review it again."
            )
        issues = (
            await db.execute(
                select(
                    i.id,
                    i.series_id,
                    i.created_at,
                    i.issue_number_text,
                    i.issue_number,
                    i.manual_skip,
                    i.status,
                    Series.monitored,
                )
                .join(Series, Series.id == i.series_id)
                .where(i.id.in_(issue_ids))
                .order_by(i.id)
            )
        ).all()
        view.issue_count = len(issues)
        if len(issues) == 1 and not self.series_ids:
            view.next_status = (
                "wanted" if issues[0].monitored and not issues[0].manual_skip else "skipped"
            )
        relationships = await _relationship_signature(
            db,
            view,
            issue_ids,
            select(f.id).where(where),
            removing_series=bool(self.series_ids),
            monitored={row.id for row in issues if row.monitored},
        )
        series = (
            list(
                await db.scalars(
                    select(Series)
                    .where(Series.id.in_(self.series_ids))
                    .order_by(Series.id)
                    .execution_options(populate_existing=True)
                )
            )
            if self.series_ids
            else []
        )
        view.titles = [a.title for a in series]
        folders: dict[Path, int | None] = {}
        if path is not None:
            if self.browser_kind == "folder":
                folders[path] = self.series_ids[0] if self.series_ids else None
        elif include_folders:
            for a in series:
                target = await SeriesService.build_delete_target(db, a)
                for folder in target.folder_paths:
                    folders[folder] = a.id
        managed = [file for file in files if file.storage_mode == LibraryFileStorageMode.MANAGED]
        ids = {file.id for file in managed}
        eligible = [
            p
            for p, sid in folders.items()
            if (sid is not None or len(managed) == len(files))
            and await _exclusive_folder(db, p, ids, sid)
        ]
        roots = (
            await db.execute(
                select(
                    LibraryRoot.id,
                    LibraryRoot.name,
                    LibraryRoot.path,
                    LibraryRoot.enabled,
                    LibraryRoot.allow_managed_writes,
                ).order_by(LibraryRoot.id)
            )
        ).all()
        digests, _ = await digest_evidence(db, managed)
        try:
            file_key, folder_key = await asyncio.to_thread(
                _inspect,
                files,
                digests,
                folders,
                eligible,
                trash,
                view,
                {a.id: a.path for a in series},
                {r.id: r.series_id for r in issues},
            )
        except OSError as exc:
            raise ValidationError(
                "Unable to review these files. Check the library paths and permissions."
            ) from exc
        for staged in tuple(view.staging_files):
            workspace = Path(staged)
            if workspace.name == "metadata.cbz":
                workspace = workspace.parent
            try:
                await require_no_archive_publication(db, workspace, include_descendants=True)
            except ValidationError:
                view.staging_files.remove(staged)
                view.reserved_staging_files.append(staged)
        if view.reserved_staging_files:
            folder_key = _digest((folder_key, view.reserved_staging_files))
        binding = _digest(
            (
                actor,
                self.series_ids,
                self.issue_id,
                path,
                self.browser_kind,
                trash,
                [(a.id, a.created_at, a.title, a.path, a.library_root_id) for a in series],
                list(map(tuple, issues)),
                relationships,
                list(map(tuple, roots)),
                file_key,
            )
        )
        return view, binding, folder_key, trash

    async def preview(self, db: AsyncSession, actor: int) -> DeletePreview:
        view, base, folders, _ = await self._snapshot(db, actor)
        actions = (
            ("records", "files", "folder")
            if self.series_ids and not self.browser_path
            else ("folder" if self.browser_kind == "folder" else "files",)
        )
        signer = _signer()
        for action in actions:
            selection = [action, base, folders if action == "folder" else None]
            # Keep the monitoring-based approval for existing API clients. A dialog
            # selects a signed outcome, not an independent, mutable status parameter.
            view.tokens[action] = signer.dumps(selection)
            if view.issue_count and not self.series_ids:
                for status in (IssueStatus.SKIPPED, IssueStatus.WANTED):
                    view.tokens[status.value] = signer.dumps([*selection, status.value])
        return view

    async def confirm(
        self,
        db: AsyncSession,
        actor: int,
        token: str,
        *,
        delete_files: bool = True,
        delete_folder: bool = False,
    ) -> DeleteReview:
        action = "folder" if delete_folder else "files" if delete_files else "records"
        try:
            expected = _signer().loads(token, max_age=900)
        except BadSignature as exc:
            raise ValidationError(
                "The deletion preview expired or is invalid. Close it and review again."
            ) from exc
        if action == "records":
            await lock_file_mutation_admission(db)
            await reserve_series_arc_work(db, self.series_ids)
        status = None
        if len(expected) == 4:
            if self.series_ids or expected[3] not in ("wanted", "skipped"):
                raise ValidationError(_CHANGED)
            status = IssueStatus(expected[3])
            expected = expected[:3]
        review = DeleteReview(self, actor, action, expected, status)
        await review.recheck(db)
        return review


@dataclass(frozen=True)
class DeleteReview:
    scope: DeleteScope
    actor: int
    action: str
    expected: list[Any]
    issue_status: IssueStatus | None = None

    async def recheck(
        self, db: AsyncSession, plans: list[RemovalPlan] | None = None, *, trash: Path | None = None
    ) -> None:
        view, base, folders, destination = await self.scope._snapshot(
            db, self.actor, include_folders=self.action == "folder"
        )
        if self.expected != [self.action, base, folders if self.action == "folder" else None]:
            raise ValidationError(_CHANGED)
        if plans is not None:
            if destination != trash:
                raise ValidationError(_CHANGED)
            selected = {Path(p) for p in view.folders} if self.action == "folder" else set()
            expected = selected | {
                Path(p)
                for p in view.files
                if not any(Path(p).is_relative_to(folder) for folder in selected)
            }
            if {p.source for p in plans} != expected:
                raise ValidationError(_CHANGED)
