"""Single-transfer reviews expose no remote IDs or client configuration."""

from typing import Literal, Self

from pydantic import BaseModel, StrictBool, model_validator

from pullbox.api.v2.contracts import Input
from pullbox.schemas.api_acquisition import DownloadRecord, Token

type TransferAction = Literal["retry", "cancel"]
type TransferEffect = Literal[
    "retry_once",
    "stop_scheduled_retry",
    "cancel_transfer",
    "stop_paused_direct",
    "recreate_missing_bundle",
]


class TransferRequest(Input):
    action: TransferAction


class TransferPreview(BaseModel):
    download: DownloadRecord
    action: TransferAction
    effect: TransferEffect
    confirmation: Token


class ConfirmTransfer(Input):
    confirmation: Token
    confirm_retry: StrictBool = False
    confirm_cancel: StrictBool = False

    @model_validator(mode="after")
    def exactly_one(self) -> Self:
        if self.confirm_retry == self.confirm_cancel:
            raise ValueError("Approve exactly one transfer action.")
        return self

    @property
    def action(self) -> TransferAction:
        return "retry" if self.confirm_retry else "cancel"


class TransferResult(BaseModel):
    download_id: int
    action: TransferAction
    state: Literal["sent", "unconfirmed", "cancelled"]
