"""Explicit review and one-use approval of existing client transfers."""

from fastapi import APIRouter, Depends, Request, Response

from pullbox.api.deps import DbSession
from pullbox.api.v2.acquisition import Operator, acquire
from pullbox.api.v2.acquisition_reads import download_records
from pullbox.api.v2.catalog import RecordId
from pullbox.schemas.api_transfers import (
    ConfirmTransfer,
    TransferPreview,
    TransferRequest,
    TransferResult,
)
from pullbox.services import api_transfers as transfers
from pullbox.services.api_acquisition import ReviewStore


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/downloads/{download_id}", dependencies=[Depends(_no_store)])


def _reviews(request: Request) -> ReviewStore[transfers.Approval]:
    state = request.app.state
    if not hasattr(state, "transfer_reviews"):
        state.transfer_reviews = ReviewStore[transfers.Approval]()
    store: ReviewStore[transfers.Approval] = state.transfer_reviews
    return store


@router.post("/preview", openapi_extra=acquire.schema)
async def preview_transfer(
    request: Request,
    session: DbSession,
    download_id: RecordId,
    key: Operator,
    body: TransferRequest,
) -> TransferPreview:
    """Review a retry, active cancellation or scheduled retry stop without client I/O."""
    plan = await transfers.prepare(session, download_id, body.action)
    (record,) = await download_records(session, [plan.row])
    return TransferPreview(
        download=record,
        action=body.action,
        effect=plan.effect,
        confirmation=_reviews(request).offer(
            transfers.Approval(key, download_id, body.action, plan.proof)
        ),
    )


@router.post(
    "/confirm",
    openapi_extra=acquire.schema,
    responses={
        202: {"model": TransferResult, "description": "Unconfirmed handoff. Do not resend."}
    },
)
async def confirm_transfer(
    request: Request,
    response: Response,
    session: DbSession,
    download_id: RecordId,
    key: Operator,
    body: ConfirmTransfer,
) -> TransferResult:
    """Apply only the reviewed action. Never replace files, clear holds or remove history."""
    choice = _reviews(request).consume(
        body.confirmation,
        lambda item: (
            item.key == key and item.download_id == download_id and item.action == body.action
        ),
    )
    if choice is None:
        raise transfers.changed()
    result = await transfers.confirm(session, choice)
    if result.state == "unconfirmed":
        response.status_code = 202
    return result
