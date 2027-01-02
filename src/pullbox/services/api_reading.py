"""Owner-local reading decisions. Use the reader's existing state and ordering rules."""

import hashlib
import json

from sqlalchemy import false, null, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError, PullboxError, ValidationError
from pullbox.models import Issue, Series, StoryArc
from pullbox.models.reader import IssueReaderState, SeriesReaderBookmark, StoryArcReaderBookmark
from pullbox.models.story_arc import IssueStoryArc
from pullbox.schemas.api_reading import (
    ArcPosition,
    Bookmark,
    Completion,
    Progress,
    SeriesPosition,
    WantToRead,
)
from pullbox.services.reader_arc_bookmarks import load_arc_read_action, save_arc_bookmark
from pullbox.services.reader_content_service import (
    ReaderManifest,
    ResolvedReaderSource,
    current_reader_registration,
)
from pullbox.services.reader_state_service import (
    ReaderStateTransition,
    ReaderStateValidationError,
    save_series_bookmark,
    set_reader_completion,
    set_want_to_read,
    update_reader_progress,
)
from pullbox.services.reading_query_service import (
    ReaderIssueAccess,
    load_reader_issue_access,
    load_series_read_action,
)


def changed() -> PullboxError:
    return PullboxError(
        "Reading state, bookmark or file changed. Reload before saving.", "READER_CHANGED", 409
    )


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


async def bookmark(
    db: AsyncSession, user_id: int, target: int, *, arc: bool, lock: bool = False
) -> Bookmark:
    parent = StoryArc if arc else Series
    if not await db.scalar(select(parent.id).where(parent.id == target)):
        raise NotFoundError("StoryArc" if arc else "Series", target)
    if arc:
        model = StoryArcReaderBookmark
        query = select(model.id, model.updated_at, model.issue_id, model.entry_id).where(
            model.user_id == user_id, model.story_arc_id == target
        )
    else:
        series = SeriesReaderBookmark
        query = select(series.id, series.updated_at, series.issue_id, null()).where(
            series.user_id == user_id, series.series_id == target
        )
    saved = (await db.execute(query.with_for_update() if lock else query)).one_or_none()
    evidence = [user_id, arc, target, list(saved) if saved else None]
    revision = hashlib.sha256(json.dumps(evidence, default=str).encode()).hexdigest()
    if arc:
        action = await load_arc_read_action(db, user_id=user_id, arc_id=target)
        issue_id, entry_id = action.issue_id, action.entry_id
    else:
        start = await load_series_read_action(db, user_id=user_id, series_id=target)
        issue_id, entry_id = start.issue_id, None
    return Bookmark(
        saved=saved is not None,
        available=issue_id is not None,
        issue_id=issue_id,
        entry_id=entry_id,
        revision=revision,
    )


async def save_position(
    db: AsyncSession, user_id: int, issue_id: int, context: SeriesPosition | ArcPosition
) -> Bookmark:
    await _lock_issue(db, issue_id)
    return await _save_locked_position(db, user_id, issue_id, context)


async def _save_locked_position(
    db: AsyncSession, user_id: int, issue_id: int, context: SeriesPosition | ArcPosition
) -> Bookmark:
    target = context.story_arc_id if isinstance(context, ArcPosition) else context.series_id
    arc = isinstance(context, ArcPosition)
    before = await bookmark(db, user_id, target, arc=arc, lock=True)
    if before.revision != context.expected_revision:
        raise changed()
    if isinstance(context, ArcPosition):
        await db.scalar(
            select(IssueStoryArc.id).where(IssueStoryArc.id == context.entry_id).with_for_update()
        )
        saved = await save_arc_bookmark(
            db,
            user_id=user_id,
            arc_id=target,
            entry_id=context.entry_id,
            issue_id=issue_id,
            insert_only=not before.saved,
        )
    else:
        saved = await save_series_bookmark(
            db, user_id=user_id, series_id=target, issue_id=issue_id, insert_only=not before.saved
        )
    if not saved:
        raise changed()
    return await bookmark(db, user_id, target, arc=arc)


async def save_progress(
    db: AsyncSession,
    user_id: int,
    source: ResolvedReaderSource,
    manifest: ReaderManifest,
    body: Progress,
) -> tuple[ReaderStateTransition, Bookmark]:
    iid = source.issue_id
    await _lock_issue(db, iid)
    if not await current_reader_registration(db, source):
        raise changed()
    await _check_version(db, user_id, iid, body.expected_version)
    try:
        result = await update_reader_progress(
            db,
            user_id=user_id,
            issue_id=iid,
            revision=body.revision,
            page_count=body.page_count,
            page_index=body.page_index,
            expected_revision=manifest.revision,
            expected_page_count=manifest.page_count,
            completion_candidate=body.completion_candidate,
            reread_started=body.reread_started,
        )
    except ReaderStateValidationError as exc:
        if exc.code in {"stale_revision", "page_count_mismatch"}:
            raise changed() from exc
        raise ValidationError(str(exc)) from exc
    _checked(result, body.expected_version)
    saved = await _save_locked_position(db, user_id, iid, body.bookmark)
    return result, saved
