"""Library-only structured edits and explicit comparisons with linked providers."""

from typing import Annotated, Self

from fastapi import APIRouter, Depends, Request
from pydantic import model_validator

from pullbox.api.deps import DbSession, Settings
from pullbox.api.v1.locg_links import get_discovery
from pullbox.api.v2.catalog import RecordId, metadata_conflict, read
from pullbox.api.v2.catalog_edits import _editor_errors, _stale, is_provider_choice, write
from pullbox.api.v2.contracts import Input
from pullbox.core.exceptions import ValidationError
from pullbox.models import Issue, Series
from pullbox.schemas.issue_metadata_editor import IssueLibraryRead, IssueMetadataEditorReview
from pullbox.schemas.metadata_sources import Comparison
from pullbox.services.api_catalog import require_record
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.issue_editor_sources import compare_issue_sources
from pullbox.services.issue_library_editor import (
    issue_editor_state,
    read_issue_library,
    save_issue_library,
)
from pullbox.services.issue_metadata_editor import issue_library_revision
from pullbox.services.series_editor_sources import compare_series_sources

router = APIRouter()
Reader = Annotated[ApiPrincipal, Depends(read)]
Editor = Annotated[ApiPrincipal, Depends(write)]


class LibraryEdits(IssueMetadataEditorReview):
    @model_validator(mode="after")
    def require_review(self) -> Self:
        if (
            not self.library_revision
            or not self.edits
            or any(
                edit.protect is None
                or edit.source not in {"custom", "clear", "reset", "library"}
                or (edit.selection is not None and not is_provider_choice(edit.selection))
                for edit in self.edits.values()
            )
        ):
            raise ValueError("Supply a current library revision and explicit library edits.")
        return self


@router.get("/issues/{issue_id}/metadata-editor", openapi_extra=read.schema)
async def issue_options(
    session: DbSession, issue_id: RecordId, principal: Reader
) -> IssueLibraryRead:
    """Read saved fields, allowed roles, relationship options and their current revisions."""
    await require_record(session, Issue, issue_id)
    try:
        return await read_issue_library(session, issue_id)
    except (ValidationError, ValueError) as exc:
        raise metadata_conflict() from exc


@router.patch("/issues/{issue_id}/metadata-editor", openapi_extra=write.schema)
async def edit_issue_library(
    session: DbSession, issue_id: RecordId, body: LibraryEdits, principal: Editor
) -> IssueLibraryRead:
    """Review a structured issue change without pulling provider data or writing XML."""
    await require_record(session, Issue, issue_id)
    with _editor_errors():
        state = await issue_editor_state(session, issue_id)
        if issue_library_revision(state) != body.library_revision:
            raise _stale()
        return await save_issue_library(session, issue_id, body)


async def _compare(
    request: Request,
    session: DbSession,
    settings: Settings,
    kind: type[Issue] | type[Series],
    pk: int,
    *,
    remote: bool,
) -> Comparison:
    try:
        if kind is Issue:
            await require_record(session, Issue, pk)
            result = await compare_issue_sources(
                session,
                pk,
                remote=remote,
                gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
                locg=get_discovery(request),
            )
        else:
            await require_record(session, Series, pk)
            result = await compare_series_sources(
                session,
                pk,
                remote=remote,
                gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
                locg=get_discovery(request),
            )
    except (ValueError, ValidationError) as exc:
        raise metadata_conflict() from exc
    if not remote:
        # A read may inspect local evidence, but must not commit editor observations.
        await session.rollback()
    # Comparisons release the original snapshot during I/O. Restore last use
    # and verify the current key before returning the new selection proofs.
    await (write if remote else read)(session, request.headers.get("X-API-Key"))
    return result


@router.get("/issues/{issue_id}/provider-values", openapi_extra=read.schema)
async def issue_sources(
    request: Request, session: DbSession, issue_id: RecordId, settings: Settings, principal: Reader
) -> Comparison:
    return await _compare(request, session, settings, Issue, issue_id, remote=False)


@router.post("/issues/{issue_id}/provider-values", openapi_extra=write.schema)
async def fetch_issue_sources(
    request: Request,
    session: DbSession,
    issue_id: RecordId,
    settings: Settings,
    principal: Editor,
    body: Input | None = None,
) -> Comparison:
    return await _compare(request, session, settings, Issue, issue_id, remote=True)


@router.get("/series/{series_id}/provider-values", openapi_extra=read.schema)
async def series_sources(
    request: Request, session: DbSession, series_id: RecordId, settings: Settings, principal: Reader
) -> Comparison:
    return await _compare(request, session, settings, Series, series_id, remote=False)


@router.post("/series/{series_id}/provider-values", openapi_extra=write.schema)
async def fetch_series_sources(
    request: Request,
    session: DbSession,
    series_id: RecordId,
    settings: Settings,
    principal: Editor,
    body: Input | None = None,
) -> Comparison:
    return await _compare(request, session, settings, Series, series_id, remote=True)
