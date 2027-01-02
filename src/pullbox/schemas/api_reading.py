"""Private reader projections and revision-bound API v2 commands."""

from typing import Annotated, Literal

from pydantic import BaseModel, Field, StrictBool, StrictInt

from pullbox.api.v2.contracts import Input, Page
from pullbox.models.library import FileFormat
from pullbox.schemas.reader import ReaderStateResponse, ReaderStoryArcOption

type PositiveId = Annotated[StrictInt, Field(ge=1, le=2**31 - 1)]
type BookmarkRevision = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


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


class ReadingManifest(BaseModel):
    issue_id: int
    series_id: int
    number: str
    title: str
    subtitle: str | None
    format: FileFormat
    revision: str
    page_count: int
    initial_page_index: int
    state: ReaderStateResponse
    reading_arcs: list[ReaderStoryArcOption]


class Bookmark(BaseModel):
    saved: bool
    available: bool
    issue_id: int | None
    entry_id: int | None
    revision: str


class SeriesPosition(Input):
    series_id: PositiveId
    expected_revision: BookmarkRevision


class ArcPosition(Input):
    story_arc_id: PositiveId
    entry_id: PositiveId
    expected_revision: BookmarkRevision


class SaveSeries(Input):
    issue_id: PositiveId
    expected_revision: BookmarkRevision


class SaveArc(SaveSeries):
    entry_id: PositiveId


class StateCommand(Input):
    expected_version: StrictInt = Field(ge=0, le=2**31 - 1)


class Completion(StateCommand):
    completed: StrictBool


class WantToRead(StateCommand):
    want_to_read: StrictBool


class Progress(StateCommand):
    revision: str = Field(pattern=r"^[0-9a-f]{32}$")
    page_count: PositiveId
    page_index: StrictInt = Field(ge=0, le=2**31 - 1)
    completion_candidate: StrictBool = False
    reread_started: StrictBool = False
    bookmark: SeriesPosition | ArcPosition


class SavedProgress(BaseModel):
    state: ReaderStateResponse
    bookmark: Bookmark
