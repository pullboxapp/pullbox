"""Review release blocks without contacting a provider or starting an acquisition."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response

from pullbox.api.deps import DbSession
from pullbox.api.v2.acquisition import Operator, acquire
from pullbox.api.v2.catalog import RecordId, read
from pullbox.api.v2.contracts import Input
from pullbox.schemas.api_blocklist import (
    BlocklistQuery,
    BlockRecord,
    ConfirmUnblock,
    UnblockPreview,
    UnblockResult,
)
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.services import api_blocklist as blocks
from pullbox.services.api_acquisition import ReviewStore
from pullbox.services.blocklist_service import BlocklistService


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


def _reviews(request: Request) -> ReviewStore[blocks.Removal]:
    state = request.app.state
    if not hasattr(state, "blocklist_reviews"):
        state.blocklist_reviews = ReviewStore[blocks.Removal]()
    store: ReviewStore[blocks.Removal] = state.blocklist_reviews
    return store


router = APIRouter(prefix="/blocklist", dependencies=[Depends(_no_store)])


@router.get("", dependencies=[Depends(read)], openapi_extra=read.schema)
async def blocklist_entries(
    session: DbSession, query: Annotated[BlocklistQuery, Query()]
) -> PaginatedResponse[BlockRecord]:
    """Read blocks with current library identities and failure cleanup dates."""
    entries, total = await BlocklistService.list_entries(
        session,
        limit=query.limit,
        offset=query.offset,
        reason=query.reason,
        series_id=query.series_id,
        search=query.q,
        sort=query.sort,
        route_only=None if query.block_type is None else query.block_type == "direct_route",
    )
    return query.result(await blocks.records(session, entries), total)


@router.get("/{entry_id}", dependencies=[Depends(read)], openapi_extra=read.schema)
async def blocklist_entry(session: DbSession, entry_id: RecordId) -> BlockRecord:
    """Read one release title or direct route block without its private locator."""
    row = await blocks.entry(session, entry_id)
    (record,) = await blocks.records(session, [row])
    return record


@router.post("/{entry_id}/unblock/preview", openapi_extra=acquire.schema)
async def preview_unblock(
    session: DbSession, entry_id: RecordId, body: Input, key: Operator, request: Request
) -> UnblockPreview:
    """Review one removal and its scope. Does not change future eligibility."""
    return await blocks.preview(session, entry_id, key, _reviews(request))


@router.post("/{entry_id}/unblock/confirm", openapi_extra=acquire.schema)
async def confirm_unblock(
    session: DbSession, entry_id: RecordId, body: ConfirmUnblock, key: Operator, request: Request
) -> UnblockResult:
    """Remove just the reviewed block. Other decisions and transfers remain unchanged."""
    return await blocks.confirm(session, entry_id, key, _reviews(request), body)
