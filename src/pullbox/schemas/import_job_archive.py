"""Import history archive and reviewed cleanup requests."""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 - Pydantic resolves this at runtime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from pullbox.models.import_job import ImportFileHandlingMode, ImportJobStatus  # noqa: TC001


class HistorySelection(BaseModel):
    """Only the current history can be cleaned up, across all matching pages."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    search: str = Field(default="", max_length=1000)
    status: ImportJobStatus | Literal["", "follow_up"] = ""
    handling: ImportFileHandlingMode | Literal[""] = ""

    def filters(self) -> dict[str, str]:
        return {"search": self.search, "status": self.status, "handling": self.handling}


class ArchiveHistoryRequest(HistorySelection):
    preview_token: str = Field(min_length=1, max_length=8192)


class ClearHistoryRequest(ArchiveHistoryRequest):
    confirmation: Literal["CLEAR"]


class ImportJobArchiveResponse(BaseModel):
    """Current archive state for one import job."""

    job_id: int
    archived: bool
    archived_at: datetime | None
