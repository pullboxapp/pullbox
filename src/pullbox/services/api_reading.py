"""Owner-local reading decisions. Use the reader's existing state and ordering rules."""

from sqlalchemy import false, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError, PullboxError
from pullbox.models import Issue
from pullbox.models.reader import IssueReaderState
from pullbox.schemas.api_reading import (
    Completion,
    WantToRead,
)
from pullbox.services.reader_state_service import (
    ReaderStateTransition,
    set_reader_completion,
    set_want_to_read,
)
from pullbox.services.reading_query_service import (
    ReaderIssueAccess,
    load_reader_issue_access,
)


def changed() -> PullboxError:
    return PullboxError("Reading state changed. Reload before saving.", "READER_CHANGED", 409)


async def access(db: AsyncSession, issue_id: int) -> ReaderIssueAccess:
    record = await load_reader_issue_access(db, issue_id=issue_id)
    if record is None:
        raise NotFoundError("Issue", issue_id)
    return record


async def _lock_issue(db: AsyncSession, issue_id: int) -> None:
    # SQLite needs a writer reservation before the first version/position read.
    if db.get_bind().dialect.name == "sqlite":
        await db.execute(
            update(IssueReaderState)
            .where(false())
            .values(state_version=IssueReaderState.state_version)
        )
    found = await db.scalar(select(Issue.id).where(Issue.id == issue_id).with_for_update())
    if not found:
        raise NotFoundError("Issue", issue_id)


async def _check_version(db: AsyncSession, user_id: int, issue_id: int, expected: int) -> None:
    version = await db.scalar(
        select(IssueReaderState.state_version)
        .where(IssueReaderState.user_id == user_id, IssueReaderState.issue_id == issue_id)
        .with_for_update()
    )
    if (version or 0) != expected:
        raise changed()


def _checked(transition: ReaderStateTransition, expected: int) -> ReaderStateTransition:
    # A browser can win a first insert when there was no row to lock.
    if transition.after.state_version != expected + int(transition.changed):
        raise changed()
    return transition


async def update_flags(
    db: AsyncSession, user_id: int, issue_id: int, body: Completion | WantToRead
) -> ReaderStateTransition:
    await _lock_issue(db, issue_id)
    await _check_version(db, user_id, issue_id, body.expected_version)
    if isinstance(body, Completion):
        result = await set_reader_completion(
            db, user_id=user_id, issue_id=issue_id, completed=body.completed
        )
    else:
        if body.want_to_read and not (await access(db, issue_id)).readable:
            raise PullboxError("A readable library file is required.", "ISSUE_NOT_READABLE", 409)
        result = await set_want_to_read(
            db, user_id=user_id, issue_id=issue_id, enabled=body.want_to_read
        )
    return _checked(result, body.expected_version)
