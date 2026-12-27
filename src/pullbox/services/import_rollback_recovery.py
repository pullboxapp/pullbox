"""Summarize rollback work without changing the action journal or retry scope."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import func, select

from pullbox.models.import_job import ImportJob, ImportJobAction, ImportJobActionStatus
from pullbox.services.import_file_edit_history import PRESERVED_EDIT_MESSAGE

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

_FILE_PREVIEW_LIMIT = 10


@dataclass(frozen=True, slots=True)
class RollbackRecovery:
    action_count: int
    preserved_count: int
    other_count: int
    file_count: int = 0
    files: tuple[str, ...] = ()

    @property
    def count(self) -> int:
        return self.file_count + self.other_count

    @property
    def file_message(self) -> str | None:
        if not self.file_count:
            return None
        subject = "1 file" if self.file_count == 1 else f"{self.file_count} files"
        if self.other_count:
            noun = "action" if self.other_count == 1 else "actions"
            subject += f" and {self.other_count} other {noun}"
        verb = "requires" if self.count == 1 else "require"
        return f"{subject} {verb} manual recovery."


async def load_rollback_recovery(
    session: AsyncSession, job: ImportJob, failed_count: int
) -> RollbackRecovery:
    """Count preserved edits separately and group only identified Clean Library files."""
    failed = (
        ImportJobAction.import_job_id == job.id,
        ImportJobAction.status == ImportJobActionStatus.ROLLBACK_FAILED,
    )
    preserved = int(
        await session.scalar(
            select(func.count(ImportJobAction.id)).where(
                *failed, ImportJobAction.error_message == PRESERVED_EDIT_MESSAGE
            )
        )
        or 0
    )
    actions = failed_count - preserved
    if not actions or (job.progress_snapshot or {}).get("clean_library_adoption") is not True:
        return RollbackRecovery(actions, preserved, actions)

    # A placement and its registration share both keys. Never merge by basename,
    # or conflate separate destinations of the same imported file after retries.
    file_id = ImportJobAction.payload["imported_file_id"].as_string()
    destination = ImportJobAction.payload["destination_path"].as_string()
    groups = await session.stream(
        select(file_id, destination, func.count(ImportJobAction.id))
        .where(
            *failed,
            ImportJobAction.error_message.is_distinct_from(PRESERVED_EDIT_MESSAGE),
            ImportJobAction.action_type.in_(
                ("library_file_placement_started", "library_file_registered")
            ),
        )
        .group_by(file_id, destination)
        .order_by(destination, file_id)
        .execution_options(yield_per=500)
    )
    files: list[str] = []
    file_count = 0
    other = actions
    async for fid, path, count in groups:
        if (
            not re.fullmatch(r"[1-9][0-9]*", str(fid))
            or not isinstance(path, str)
            or not path.strip()
        ):
            continue
        other -= count
        file_count += 1
        if len(files) < _FILE_PREVIEW_LIMIT:
            files.append(path)
    return RollbackRecovery(actions, preserved, other, file_count, tuple(files))
