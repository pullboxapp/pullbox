"""Translate explicit, revision-bound decisions into library-only editor commands."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Literal, Self

from fastapi import APIRouter, Depends, Request
from pydantic import Field, StrictBool, StrictInt, StrictStr, model_validator
from sqlalchemy.exc import IntegrityError

from pullbox.api.deps import DbSession
from pullbox.api.v2.access import Require
from pullbox.api.v2.catalog import RecordId, get_arc, get_issue, get_series
from pullbox.api.v2.contracts import Input
from pullbox.core.api_keys import ApiScope
from pullbox.core.exceptions import NotFoundError, PullboxError
from pullbox.models import Issue, StoryArc
from pullbox.models.story_arc import StoryArcLifecycle
from pullbox.schemas.api_catalog import ArcDetail, IssueDetail, SeriesDetail
from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
from pullbox.schemas.metadata_sources import EditorSelection
from pullbox.schemas.series_metadata_editor import SeriesMetadataEditorReview
from pullbox.schemas.story_arc_editor import ArcEditorField, ArcEditorPatch
from pullbox.services.api_catalog import require_record
from pullbox.services.issue_library_editor import issue_editor_state, save_issue_library
from pullbox.services.issue_metadata_editor import issue_library_revision
from pullbox.services.metadata_baselines import MetadataBaselineConflictError
from pullbox.services.series_metadata_editor import prepare_series_editor, save_series_editor
from pullbox.services.story_arc_metadata_editor import arc_metadata_editor
from pullbox.services.story_arc_service import StoryArcConflictError, StoryArcNotFoundError

write = Require(ApiScope.READ, ApiScope.METADATA)
router = APIRouter(dependencies=[Depends(write)])

type Revision = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
type SeriesField = Literal[
    "title",
    "sort_title",
    "publication_titles",
    "description",
    "publisher",
    "imprint",
    "country",
    "language",
    "year_start",
    "year_end",
    "volume",
    "volume_count",
    "status",
    "distribution",
    "publication_notes",
    "genres",
    "keywords",
]
type IssueField = Literal[
    "title",
    "alternative_number",
    "description",
    "notes",
    "review",
    "imprint",
    "genres",
    "keywords",
    "store_date",
    "cover_date",
    "foc_date",
    "publication_date",
    "publication_frequency",
    "catalog_page_count",
    "content_rating",
    "prices",
    "isbn",
    "upc",
    "gtin",
    "indicia_publisher",
    "cover_brands",
    "distributor_sku",
    "cover_color",
    "interior_color",
    "cover_type",
    "paper_stock",
    "dimensions",
    "publication_type",
    "issue_designation",
    "publication_binding",
    "construction",
    "publishing_format",
    "publication_edition",
    "distribution",
    "volume_designation",
    "volume_number",
    "story_titles",
    "reprints",
    "story_arcs",
    "web_links",
]
_LABELS = {"keywords", "genres", "cover_brands", "reprints", "story_titles"}


class Decision(Input):
    action: Literal["set", "clear", "reset"]
    value: (
        Annotated[StrictStr, Field(max_length=200000)]
        | StrictInt
        | list[StrictStr]
        | list[dict[str, StrictStr | StrictInt | StrictBool | None]]
        | None
    ) = None
    protect: StrictBool | None = None

    @model_validator(mode="after")
    def validate_action(self) -> Self:
        if self.action == "set":
            if self.value is None or (isinstance(self.value, str) and not self.value.strip()):
                raise ValueError("Set requires a value.")
            if isinstance(self.value, list) and not 1 <= len(self.value) <= 128:
                raise ValueError("Use a non-empty list or clear the field.")
        elif "value" in self.model_fields_set:
            raise ValueError("Only set accepts a value.")
        if "protect" in self.model_fields_set and (self.action == "reset" or self.protect is None):
            raise ValueError("Reset already removes protection.")
        return self

    @property
    def protected(self) -> bool:
        return self.action != "reset" and self.protect is not False

    def editor_value(self, field: str) -> object:
        if self.action != "set":
            return None
        value = self.value
        if field in _LABELS:
            if not isinstance(value, list) or not all(
                isinstance(v, str) and v.strip() and len(v.splitlines()) == 1 for v in value
            ):
                raise ValueError("Enter one label per array entry.")
            return "\n".join(str(v) for v in value)
        if field in {"publication_titles", "story_arcs", "web_links"}:
            if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
                raise ValueError("Expected structured entries.")
            return value
        if field in {"year_start", "year_end", "volume_count"}:
            if not isinstance(value, int):
                raise ValueError("Expected an integer.")
            return value
        if field in {"catalog_page_count", "volume_number"} and isinstance(value, int):
            return str(value)
        if not isinstance(value, str):
            raise ValueError("Expected text.")
        return value


def is_provider_choice(selection: EditorSelection) -> bool:
    return selection.source not in {"series.json", "ComicInfo.xml", "MetronInfo.xml"}


class ProviderDecision(Decision):
    selection: EditorSelection | None = None

    @model_validator(mode="after")
    def validate_selection(self) -> Self:
        if self.selection and (self.action != "set" or not is_provider_choice(self.selection)):
            raise ValueError("Only set can select a verified provider value.")
        return self


class SeriesPatch(Input):
    expected_revision: Revision
    edits: dict[SeriesField, ProviderDecision] = Field(min_length=1)


class IssuePatch(Input):
    expected_revision: Revision
    edits: dict[IssueField, ProviderDecision] = Field(min_length=1)


class ArcPatch(Input):
    expected_revision: str = Field(pattern=r"^[1-9][0-9]{0,9}$")
    edits: dict[ArcEditorField, Decision] = Field(min_length=1)


def _stale() -> PullboxError:
    return PullboxError("Read the latest record before editing again.", "STALE_REVISION", 409)


@contextmanager
def _editor_errors() -> Iterator[None]:
    # Do not return validator input, stored evidence or database exception text.
    try:
        yield
    except (StoryArcConflictError, MetadataBaselineConflictError, IntegrityError) as exc:
        raise PullboxError(
            "Review the record and its protections before retrying.", "METADATA_CONFLICT", 409
        ) from exc
    except ValueError as exc:
        raise PullboxError(
            "Check the selected metadata values and field combinations.", "VALIDATION_ERROR", 422
        ) from exc


@router.patch("/series/{series_id}", openapi_extra=write.schema)
async def edit_series(
    session: DbSession, series_id: RecordId, body: SeriesPatch, request: Request
) -> SeriesDetail:
    await session.flush()
    with _editor_errors():
        review = SeriesMetadataEditorReview.model_validate(
            {
                "mode": "library_only",
                "edits": {
                    field: {
                        "action": edit.action,
                        "value": edit.editor_value(field),
                        "selection": edit.selection,
                        "protect_from_refresh": None if edit.action == "reset" else edit.protected,
                    }
                    for field, edit in body.edits.items()
                },
            }
        )
        prepared = await prepare_series_editor(session, series_id, review)
        if body.expected_revision != prepared.preview.library_key:
            raise _stale()
        if any(not f.editable and f.selected for f in prepared.preview.editor_fields):
            raise ValueError("Not editable.")
        await save_series_editor(session, series_id, review, prepared.preview.review_key)
    # The series editor releases its initial snapshot before acquiring the write lock.
    # Recheck grants and record last use in the transaction that will actually commit.
    await write(session, request.headers.get("X-API-Key"))
    await session.flush()
    return await get_series(session, series_id)


@router.patch("/issues/{issue_id}", openapi_extra=write.schema)
async def edit_issue(session: DbSession, issue_id: RecordId, body: IssuePatch) -> IssueDetail:
    await require_record(session, Issue, issue_id)
    with _editor_errors():
        state = await issue_editor_state(session, issue_id)
        if body.expected_revision != issue_library_revision(state):
            raise _stale()
        review = IssueMetadataEditorReview.model_validate(
            {
                "library_revision": body.expected_revision,
                "edits": {
                    ("page_count" if field == "catalog_page_count" else field): {
                        "source": "custom" if edit.action == "set" else edit.action,
                        "protect": edit.protected,
                        "value": edit.editor_value(field),
                        "selection": edit.selection,
                    }
                    for field, edit in body.edits.items()
                },
            }
        )
        await save_issue_library(session, issue_id, review)
    return await get_issue(session, issue_id)


@router.patch("/story-arcs/{arc_id}", openapi_extra=write.schema)
async def edit_arc(session: DbSession, arc_id: RecordId, body: ArcPatch) -> ArcDetail:
    row = await require_record(session, StoryArc, arc_id)
    if row.lifecycle != StoryArcLifecycle.ACTIVE:
        raise PullboxError("Archived Story Arcs cannot be edited.", "METADATA_CONFLICT", 409)
    if body.expected_revision != str(row.revision):
        raise _stale()
    with _editor_errors():
        patch = ArcEditorPatch.model_validate(
            {
                "expected_revision": row.revision,
                "protection": {field: edit.protected for field, edit in body.edits.items()},
                **{
                    field: edit.editor_value(field)
                    for field, edit in body.edits.items()
                    if edit.action != "reset"
                },
            }
        )
        try:
            await arc_metadata_editor(session, arc_id, patch)
        except StoryArcNotFoundError as exc:
            raise NotFoundError("StoryArc", arc_id) from exc
    return await get_arc(session, arc_id)
