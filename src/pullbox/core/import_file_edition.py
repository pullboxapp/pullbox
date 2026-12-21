"""Per-copy publication facts, separate from the series and its catalog issue."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from pullbox.models.issue import IssueType
from pullbox.schemas.publication import PublicationFacts


class FilePublication(PublicationFacts):
    """Retained only on the registration that owns this particular file."""

    issue_id: int
    reviewed: bool
    issue_type: IssueType

    @property
    def binding_label(self) -> str:
        if self.binding == "hardcover":
            return "HC"
        if self.binding == "trade_paperback":
            return "TPB"
        if self.binding in {"softcover", "paperback"}:
            return "Paperback"
        return ""

    @property
    def archive_format(self) -> str | None:
        # Both XML dialects have a single format, not independent binding and type.
        if self.binding == "hardcover":
            return "hardcover"
        if self.binding == "trade_paperback":
            return "tpb"
        if self.binding:
            return None
        return {
            IssueType.OMNIBUS: "omnibus",
            IssueType.GN: "graphic_novel",
            IssueType.OGN: "graphic_novel",
            IssueType.ONE_SHOT: "one_shot",
            IssueType.ANNUAL: "annual",
        }.get(self.issue_type)

    def naming_type(self, default: str) -> str:
        if self.issue_type == IssueType.ISSUE:
            return default
        if self.issue_type == IssueType.TPB and default == "volume":
            return default
        return self.issue_type.value


def saved_publication(snapshot: dict[str, Any] | None, issue_id: int) -> FilePublication | None:
    raw = (snapshot or {}).get("publication")
    if not isinstance(raw, dict) or raw.get("issue_id") != issue_id:
        return None
    try:
        return FilePublication.model_validate(raw)
    except ValidationError:
        return None
