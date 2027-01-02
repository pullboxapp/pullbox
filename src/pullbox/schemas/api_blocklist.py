"""Public Blocklist records. Direct artifact locators and failure payloads stay private."""

from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, Field, StrictBool, model_validator

from pullbox.api.v2.contracts import Input, Page
from pullbox.models.blocklist import BlocklistReason
from pullbox.schemas.api_acquisition import Token
from pullbox.schemas.publication import PublicationRead

type BlockType = Literal["title", "direct_route"]


class BlocklistQuery(Page):
    q: str = Field(default="", max_length=200)
    reason: BlocklistReason | None = None
    series_id: int | None = Field(default=None, ge=1, le=2**31 - 1)
    block_type: BlockType | None = None
    sort: str = Field(
        default="-created_at", pattern=r"^-?(title|series|release_group|reason|created_at)$"
    )


class BlockRecord(BaseModel):
    id: int
    block_type: BlockType
    release_title: str
    reason: BlocklistReason
    release_group: str | None
    route_host: str | None
    issue_id: int | None
    series_id: int | None
    series_title: str | None
    issue_number_text: str | None
    publication: PublicationRead | None
    download_history_id: int | None
    created_at: datetime
    updated_at: datetime
    cleanup_eligible_at: datetime | None


class UnblockPreview(BaseModel):
    entry: BlockRecord
    effect: Literal["remove_title_block", "remove_direct_route_block"]
    confirmation: Token


class ConfirmUnblock(Input):
    confirmation: Token
    block_type: BlockType
    confirm_unblock: StrictBool

    @model_validator(mode="after")
    def explicit(self) -> Self:
        if not self.confirm_unblock:
            raise ValueError("Confirm removal of this block.")
        return self


class UnblockResult(BaseModel):
    entry_id: int
    block_type: BlockType
    removed: Literal[True] = True
