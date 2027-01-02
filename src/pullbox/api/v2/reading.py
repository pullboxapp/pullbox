"""Scoped personal reading. No rendered pages, downloads or administrator controls."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response

from pullbox.api.deps import DbSession
from pullbox.api.reader_shared import (
    emit_reader_events,
    state_response,
)
from pullbox.api.v2.access import Require
from pullbox.api.v2.catalog import RecordId
from pullbox.config import get_settings
from pullbox.core.api_keys import ApiScope
from pullbox.core.events import get_event_bus
from pullbox.core.exceptions import PullboxError
from pullbox.schemas.api_reading import (
    Completion,
    IssueReading,
    ShelfItem,
    ShelfPage,
    WantToRead,
)
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.schemas.reader import ReaderStateMutationResponse
from pullbox.services import api_reading as reading
from pullbox.services.auth_service import ApiPrincipal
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
