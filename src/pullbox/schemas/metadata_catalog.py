"""Provider-supplied references, never proof of ownership or library selections."""

from typing import Annotated

from pydantic import ConfigDict, Field

from pullbox.core.content_classification import LocgKind
from pullbox.schemas.metadata_sources import (
    MAX_CONTENT_VALUES,
    ContentAttribution,
    ContentId,
    IndexedAppearance,
    IndexedContent,
)
from pullbox.schemas.metadata_sources import (
    CatalogCover as CatalogCover,
)

type ShortText = Annotated[str, Field(min_length=1, max_length=255)]


class LocgContent(IndexedContent):
    """Include nested evidence in the LOCG cache; synthetic keys are never provider IDs."""

    model_config = ConfigDict(strict=False)
    # The detail cache omits nulls, unlike the transient GCD index.
    title: ShortText | None = None
    feature: ShortText | None = None
    synopsis: str | None = Field(default=None, max_length=20000)
    first_line: ShortText | None = None
    job_number: str | None = Field(default=None, max_length=25)
    notes: str | None = Field(default=None, max_length=20000)
    page_count_thousandths: int | None = Field(default=None, ge=0, le=9999999999)
    external_id: str = Field(pattern=r"^(?:[1-9][0-9]{0,18}|local:[0-9a-f]{32}:[0-9]+)$")
    content_kind: LocgKind
    related_issue_external_id: ContentId | None = None
    cast_incomplete: bool = Field(default=False, exclude_if=lambda v: not v)
    credits_incomplete: bool = Field(default=False, exclude_if=lambda v: not v)
    credits: tuple[ContentAttribution, ...] = Field(default=(), max_length=MAX_CONTENT_VALUES)
    appearances: tuple[IndexedAppearance, ...] = Field(
        default=(), max_length=4 * MAX_CONTENT_VALUES
    )
