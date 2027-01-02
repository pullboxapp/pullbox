"""Private reader projections and revision-bound API v2 commands."""

from typing import Literal

from pydantic import BaseModel, Field, StrictBool, StrictInt

from pullbox.api.v2.contracts import Input, Page
from pullbox.models.library import FileFormat
from pullbox.schemas.reader import ReaderStateResponse


class ShelfPage(Page):
    view: Literal["continue", "want-to-read", "read"] = "continue"
    limit: int = Field(default=24, ge=1, le=100)


class IssueReading(BaseModel):
    issue_id: int
    readable: bool
    state: ReaderStateResponse


class ShelfItem(IssueReading):
    series_id: int
    number: str
    title: str
    subtitle: str
    book: bool
    file_format: FileFormat | None
    position_percent: int


class StateCommand(Input):
    expected_version: StrictInt = Field(ge=0, le=2**31 - 1)


class Completion(StateCommand):
    completed: StrictBool


class WantToRead(StateCommand):
    want_to_read: StrictBool
