"""Issue library-file lifecycle helpers."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import joinedload

from pullbox.config import get_settings
from pullbox.core.config_resolver import load_system_config_values
from pullbox.core.exceptions import NotFoundError, ValidationError
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile
from pullbox.services.library_disposal import dispose_files
from pullbox.utilities.settings import resolve_trash_directory

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.deletion_preview import DeleteReview


@dataclass(frozen=True, slots=True)
class IssueFileDeleteResult:
    """Result of removing the library file linked to an issue."""

    issue_id: int
    status: IssueStatus
    file_deleted: bool
    trashed: bool
    trash_path: Path | None = None


async def resolve_configured_utility_trash_dir(
    session: AsyncSession, *, expected_trash_enabled: bool | None = None
) -> Path | None:
    """Resolve the optional utility trash directory from editable app settings."""
    configs = await load_system_config_values(session, ("utility_trash_folder",))
    settings = get_settings()
    directory = resolve_trash_directory(
        configs.get("utility_trash_folder", ""),
        library_root=settings.library_root,
        data_dir=settings.data_dir,
    )
    if expected_trash_enabled is not None and expected_trash_enabled != (directory is not None):
        raise ValidationError(
            "Trash settings changed. Refresh the page and review the deletion again."
        )
    return directory


async def delete_issue_library_file(
    session: AsyncSession,
    issue_id: int,
    *,
    expected_trash_enabled: bool | None = None,
    review: DeleteReview | None = None,
) -> IssueFileDeleteResult:
    """Delete or trash the file linked to an issue and make the issue importable again."""
    result = await session.execute(
        select(Issue)
        .options(
            joinedload(Issue.series),
            joinedload(Issue.library_file).joinedload(LibraryFile.library_root),
        )
        .where(Issue.id == issue_id)
    )
    issue = result.unique().scalar_one_or_none()
    if issue is None:
        raise NotFoundError("Issue", issue_id)
    if issue.library_file is None:
        raise ValidationError("Issue does not have a linked library file.")
    library_file = issue.library_file
    file_path = Path(library_file.file_path)
    trash_dir = await resolve_configured_utility_trash_dir(
        session, expected_trash_enabled=expected_trash_enabled
    )
    removed = await dispose_files(session, [library_file], trash=trash_dir, review=review)
    trash_path = removed.get(file_path)

    await session.delete(library_file)
    mark_file_removed(issue, status=review.issue_status if review else None)
    await session.flush()

    return IssueFileDeleteResult(
        issue_id=issue.id,
        status=issue.status,
        file_deleted=file_path in removed,
        trashed=trash_path is not None,
        trash_path=trash_path,
    )


def mark_file_removed(issue: Issue, *, status: IssueStatus | None = None) -> None:
    """Reset only the state of the removed archive, not catalog metadata."""
    issue.status = status if status is not None else status_after_removal(issue)
    if status in (IssueStatus.SKIPPED, IssueStatus.WANTED):
        issue.manual_skip = status == IssueStatus.SKIPPED
    issue.integrity_status = "unchecked"
    issue.integrity_checked_at = None
    issue.integrity_details = "{}"


def status_after_removal(issue: Issue) -> IssueStatus:
    """Preserve a manual skip, otherwise follow the parent series."""
    if issue.manual_skip or issue.series is None or not issue.series.monitored:
        return IssueStatus.SKIPPED
    return IssueStatus.WANTED
