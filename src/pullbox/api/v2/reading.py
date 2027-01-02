"""Scoped personal reading. No rendered pages, downloads or administrator controls."""

from typing import Annotated

import anyio
from fastapi import APIRouter, Depends, Query, Request, Response

from pullbox.api.deps import DbSession
from pullbox.api.reader_shared import (
    content_service,
    emit_reader_events,
    manifest_initial_page,
    state_response,
)
from pullbox.api.v2.access import Require
from pullbox.api.v2.catalog import RecordId
from pullbox.config import get_settings
from pullbox.core.api_keys import ApiScope
from pullbox.core.events import get_event_bus
from pullbox.core.exceptions import PullboxError
from pullbox.core.page_sources import PageSourceError
from pullbox.schemas.api_reading import (
    ArcPosition,
    Bookmark,
    Completion,
    IssueReading,
    Progress,
    ReadingManifest,
    SaveArc,
    SavedProgress,
    SaveSeries,
    SeriesPosition,
    ShelfItem,
    ShelfPage,
    WantToRead,
)
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.schemas.reader import ReaderStateMutationResponse, ReaderStoryArcOption
from pullbox.services import api_reading as reading
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.reader_arc_order import list_reader_arcs
from pullbox.services.reader_content_service import (
    ReaderManifest,
    ReaderWorkerBusyError,
    ResolvedReaderSource,
    load_reader_source_record,
    resolve_reader_source,
)
from pullbox.services.reader_state_service import load_reader_state
from pullbox.services.reading_query_service import (
    list_continue_reading,
    list_read_issues,
    list_want_to_read,
    reading_details,
)


def _enabled(response: Response) -> None:
    if not get_settings().reader_enabled:
        raise PullboxError("Reader unavailable.", "READER_DISABLED", 404)
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(dependencies=[Depends(_enabled)])
read = Require(ApiScope.READING_READ)
write = Require(ApiScope.READING_READ, ApiScope.READING_WRITE)
Reader = Annotated[ApiPrincipal, Depends(read)]
Writer = Annotated[ApiPrincipal, Depends(write)]


@router.get("/reading", openapi_extra=read.schema)
async def shelf(
    session: DbSession, key: Reader, page: Annotated[ShelfPage, Query()]
) -> PaginatedResponse[ShelfItem]:
    load = {
        "continue": list_continue_reading,
        "read": list_read_issues,
        "want-to-read": list_want_to_read,
    }[page.view]
    result = await load(
        session, user_id=key.user_id, page=1, per_page=page.limit, offset=page.offset
    )
    rows = []
    for item in await reading_details(session, result.items):
        identity = item.identity
        assert identity is not None and item.issue_number_text is not None
        rows.append(
            ShelfItem(
                issue_id=item.issue_id,
                series_id=item.series_id,
                number=item.issue_number_text,
                title=identity.title,
                subtitle=identity.subtitle,
                book=identity.book,
                readable=item.readable,
                file_format=item.file_format,
                state=state_response(item.state),
                position_percent=item.state.position_percent,
            )
        )
    return page.result(rows, result.total)


@router.get("/reader/issues/{issue_id}/state", openapi_extra=read.schema)
async def issue_state(session: DbSession, key: Reader, issue_id: RecordId) -> IssueReading:
    access = await reading.access(session, issue_id)
    state = await load_reader_state(session, user_id=key.user_id, issue_id=issue_id)
    return IssueReading(issue_id=issue_id, readable=access.readable, state=state_response(state))


async def _open(
    request: Request, session: DbSession, issue_id: int, *, describe: bool
) -> tuple[ResolvedReaderSource, ReaderManifest]:
    try:
        record = await load_reader_source_record(session, issue_id, describe=describe)
        # Do not hold the API key's last-used write or a connection during archive I/O.
        await session.commit()
        source = await anyio.to_thread.run_sync(
            resolve_reader_source, record, abandon_on_cancel=True
        )
        manifest = await content_service(request).get_manifest(source)
    except ReaderWorkerBusyError as exc:
        raise PullboxError(
            "The comic reader is busy. Try again shortly.", "READER_BUSY", 503
        ) from exc
    except PageSourceError as exc:
        raise PullboxError(
            "The comic is not available to read.", "ISSUE_NOT_READABLE", 409
        ) from exc
    return source, manifest


@router.get("/reader/issues/{issue_id}/manifest", openapi_extra=read.schema)
async def reader_manifest(
    request: Request, session: DbSession, key: Reader, issue_id: RecordId
) -> ReadingManifest:
    source, manifest = await _open(request, session, issue_id, describe=True)
    state = await load_reader_state(session, user_id=key.user_id, issue_id=issue_id)
    arcs = await list_reader_arcs(session, issue_id)
    return ReadingManifest(
        issue_id=issue_id,
        series_id=source.series_id,
        number=source.issue_number,
        title=manifest.title,
        subtitle=manifest.subtitle,
        format=manifest.format,
        page_count=manifest.page_count,
        revision=manifest.revision,
        state=state_response(state),
        initial_page_index=manifest_initial_page(state, current_page_count=manifest.page_count),
        reading_arcs=[
            ReaderStoryArcOption(id=aid, entry_id=eid, name=title) for aid, eid, title in arcs
        ],
    )


@router.get("/reader/series/{series_id}/bookmark", openapi_extra=read.schema)
async def series_bookmark(session: DbSession, key: Reader, series_id: RecordId) -> Bookmark:
    return await reading.bookmark(session, key.user_id, series_id, arc=False)


@router.get("/reader/story-arcs/{arc_id}/bookmark", openapi_extra=read.schema)
async def arc_bookmark(session: DbSession, key: Reader, arc_id: RecordId) -> Bookmark:
    return await reading.bookmark(session, key.user_id, arc_id, arc=True)


@router.put("/reader/series/{series_id}/bookmark", openapi_extra=write.schema)
async def set_series_bookmark(
    session: DbSession, key: Writer, series_id: RecordId, body: SaveSeries
) -> Bookmark:
    target = SeriesPosition(series_id=series_id, expected_revision=body.expected_revision)
    return await reading.save_position(session, key.user_id, body.issue_id, target)


@router.put("/reader/story-arcs/{arc_id}/bookmark", openapi_extra=write.schema)
async def set_arc_bookmark(
    session: DbSession, key: Writer, arc_id: RecordId, body: SaveArc
) -> Bookmark:
    target = ArcPosition(
        story_arc_id=arc_id, entry_id=body.entry_id, expected_revision=body.expected_revision
    )
    return await reading.save_position(session, key.user_id, body.issue_id, target)


@router.put("/reader/issues/{issue_id}/progress", openapi_extra=write.schema)
async def progress(
    request: Request, session: DbSession, key: Writer, issue_id: RecordId, body: Progress
) -> SavedProgress:
    source, manifest = await _open(request, session, issue_id, describe=False)
    transition, bookmark = await reading.save_progress(session, key.user_id, source, manifest, body)
    await session.commit()
    await emit_reader_events(transition.events, get_event_bus())
    return SavedProgress(state=state_response(transition.after), bookmark=bookmark)


async def _flags(
    session: DbSession, key: Writer, issue_id: int, body: Completion | WantToRead
) -> ReaderStateMutationResponse:
    transition = await reading.update_flags(session, key.user_id, issue_id, body)
    await session.commit()
    await emit_reader_events(transition.events, get_event_bus())
    return ReaderStateMutationResponse(
        changed=transition.changed, state=state_response(transition.after)
    )


@router.put("/reader/issues/{issue_id}/completion", openapi_extra=write.schema)
async def completion(
    session: DbSession, key: Writer, issue_id: RecordId, body: Completion
) -> ReaderStateMutationResponse:
    return await _flags(session, key, issue_id, body)


@router.put("/reader/issues/{issue_id}/want-to-read", openapi_extra=write.schema)
async def want_to_read(
    session: DbSession, key: Writer, issue_id: RecordId, body: WantToRead
) -> ReaderStateMutationResponse:
    return await _flags(session, key, issue_id, body)
