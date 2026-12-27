"""Read-only comparison of restored registrations with current files and chapters."""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import lazyload

from pullbox.models.library import LibraryFile, LibraryRoot
from pullbox.models.story_arc import IssueStoryArc, StoryArc
from pullbox.services.rescan_checksums import digest_evidence
from pullbox.services.story_arc_chapter_matches import (
    can_preview,
    chapter_namespace,
    preview_chapters,
)
from pullbox.services.story_arc_membership_policy import missing_chapter_filter

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_MAX_DETAILS = 100


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _compare(path: Path, root: Path, size: int | None, digest: str | None) -> str:
    if (
        not root.is_absolute()
        or not path.is_relative_to(root)
        or path == root
        or ".." in path.parts
    ):
        return "unavailable"
    # Walk by descriptor: no component of a restored path may redirect the read.
    flags = os.O_RDONLY | os.O_NOFOLLOW
    try:
        directory = os.open("/", flags | os.O_DIRECTORY)
        try:
            for index, part in enumerate(path.parts[1:-1], start=2):
                try:
                    child = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
                except FileNotFoundError:
                    return "unavailable" if index <= len(root.parts) else "missing"
                os.close(directory)
                directory = child
            try:
                before = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                if not stat.S_ISREG(before.st_mode):
                    return "unavailable"
                fd = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=directory)
            except FileNotFoundError:
                return "missing"
        finally:
            os.close(directory)
        with os.fdopen(fd, "rb") as stream:
            if _identity(before) != _identity(os.fstat(fd)):
                return "unavailable"
            if size is not None and before.st_size != size:
                return "changed"
            if not digest:
                return "unverified"
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
            if _identity(before) != _identity(os.fstat(fd)) or _identity(before) != _identity(
                path.lstat()
            ):
                return "unavailable"
            return "verified" if actual == digest.lower() else "changed"
    except (ValueError, OSError):
        return "unavailable"


async def check_files(factory: async_sessionmaker[AsyncSession]) -> dict[str, Any]:
    result: dict[str, Any] = dict.fromkeys(
        ("verified", "missing", "changed", "unavailable", "unverified", "detached"), 0
    )
    result["examples"] = []
    cursor = 0
    while True:
        async with factory() as db:
            rows = (
                await db.execute(
                    select(LibraryFile, LibraryRoot.path, LibraryRoot.enabled)
                    .outerjoin(LibraryRoot, LibraryRoot.id == LibraryFile.library_root_id)
                    .options(lazyload("*"))
                    .where(LibraryFile.id > cursor)
                    .order_by(LibraryFile.id)
                    .limit(128)
                )
            ).all()
            if not rows:
                return result
            digests, _ = await digest_evidence(db, [row[0] for row in rows])
        # Do not pin a database snapshot or block startup on archive I/O.
        for file, root, enabled in rows:
            cursor = file.id
            outcome = "unavailable"
            if root and enabled:
                outcome = await asyncio.to_thread(
                    _compare, Path(file.file_path), Path(root), file.file_size, digests[file.id]
                )
            result[outcome] += 1
            if file.issue_id is None:
                result["detached"] += 1
            if (outcome != "verified" or not file.issue_id) and len(
                result["examples"]
            ) < _MAX_DETAILS:
                result["examples"].append(
                    {
                        "file_id": file.id,
                        "issue_id": file.issue_id,
                        "name": Path(file.file_name).name[:255],
                        "status": outcome if outcome != "verified" else "detached",
                    }
                )


async def check_chapters(factory: async_sessionmaker[AsyncSession]) -> dict[str, Any]:
    exact: set[int] = set()
    async with factory() as db:
        chapters = (
            await db.scalars(
                select(IssueStoryArc)
                .options(lazyload("*"))
                .where(missing_chapter_filter())
                .order_by(IssueStoryArc.story_arc_id, IssueStoryArc.id)
            )
        ).all()
        seen = set()
        for chapter in chapters:
            group = (
                chapter.story_arc_id,
                chapter.source_arc_id,
                chapter.source_series_id,
                chapter_namespace(chapter),
            )
            if group in seen or not can_preview(chapter):
                continue
            seen.add(group)
            # The preview checks all siblings and rejects ambiguous or occupied identities.
            preview = await preview_chapters(db, chapter, 0)
            if preview:
                exact.update(match.member_id for match in preview.matches)
        arc_ids = list(dict.fromkeys(m.story_arc_id for m in chapters))
        arcs = await db.execute(
            select(StoryArc.id, StoryArc.name)
            .where(StoryArc.id.in_(arc_ids[:_MAX_DETAILS]))
            .order_by(StoryArc.id)
        )
        return {
            "missing": len(chapters),
            "exact": len(exact),
            "arcs": [{"id": arc_id, "name": name} for arc_id, name in arcs],
        }
