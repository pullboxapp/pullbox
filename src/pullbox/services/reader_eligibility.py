"""Shared primary-file and resume rules for private reading and bookmarks."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import and_, select

from pullbox.core.page_sources import SUPPORTED_READER_FORMATS
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile

if TYPE_CHECKING:
    from sqlalchemy.sql.elements import ColumnElement


def readable_file_id() -> ColumnElement[int]:
    """Match the reader's first supported primary, never an additional copy."""
    return (
        select(LibraryFile.id)
        .where(
            LibraryFile.issue_id == Issue.id,
            LibraryFile.file_format.in_(SUPPORTED_READER_FORMATS),
        )
        .correlate(Issue)
        .order_by(LibraryFile.id)
        .limit(1)
        .scalar_subquery()
    )


def readable_issue() -> ColumnElement[bool]:
    return and_(Issue.status == IssueStatus.OWNED, readable_file_id().is_not(None))


def resumable_position(
    page_index: int | None, saved_count: int | None, current_count: int | None = None
) -> bool:
    """A metadata rewrite can change the revision without changing pagination.

    A missing registered count defers the final check to the open archive.
    """
    return (
        page_index is not None
        and saved_count is not None
        and 0 <= page_index < saved_count - 1
        and (current_count is None or saved_count == current_count)
    )
