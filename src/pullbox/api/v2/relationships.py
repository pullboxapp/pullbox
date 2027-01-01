"""Read-only issue relationships and profile navigation; no provider hydration."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import Field

from pullbox.api.deps import DbSession
from pullbox.api.v2.catalog import RecordId, metadata_conflict, read, select_page
from pullbox.api.v2.contracts import Page
from pullbox.core.content_classification import LocgKind
from pullbox.core.exceptions import NotFoundError
from pullbox.models import Issue
from pullbox.schemas.api_relationships import (
    CatalogCover,
    CharacterDetail,
    CharacterIssue,
    ContentEntry,
    CreatorBilling,
    CreatorDetail,
    CreatorIssue,
    DigitalCopy,
    SavedCharacter,
    SubjectDetail,
    SubjectIssue,
)
from pullbox.schemas.issue_subjects import SavedSubject
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.services import (
    api_contents,
    api_relationships,
    character_issues,
    creator_issues,
    subject_relationships,
)
from pullbox.services.api_catalog import require_record

router = APIRouter(dependencies=[Depends(read)])


class RolePage(Page):
    role: str | None = Field(default=None, min_length=1, max_length=100)


class ContentsPage(Page):
    kind: LocgKind | None = None


class SubjectsPage(Page):
    kind: Literal["teams", "locations", "universes"] | None = None


def _page[T](page: Page, rows: list[T]) -> PaginatedResponse[T]:
    return page.result(rows[page.offset : page.offset + page.limit], len(rows))


@router.get("/issues/{issue_id}/creators", openapi_extra=read.schema)
async def issue_creators(
    session: DbSession, issue_id: RecordId, page: Annotated[Page, Query()]
) -> PaginatedResponse[CreatorBilling]:
    """Saved bylines, grouped only when a profile resolves."""
    await require_record(session, Issue, issue_id)
    try:
        return _page(page, await api_relationships.bylines(session, issue_id))
    except ValueError as exc:
        raise metadata_conflict() from exc


@router.get("/issues/{issue_id}/characters", openapi_extra=read.schema)
async def issue_characters(
    session: DbSession, issue_id: RecordId, page: Annotated[Page, Query()]
) -> PaginatedResponse[SavedCharacter]:
    """Saved cast in library order, not supplemental appearances."""
    await require_record(session, Issue, issue_id)
    return _page(page, await api_relationships.cast(session, issue_id))


@router.get("/issues/{issue_id}/subjects", openapi_extra=read.schema)
async def issue_subjects(
    session: DbSession, issue_id: RecordId, page: Annotated[SubjectsPage, Query()]
) -> PaginatedResponse[SavedSubject]:
    """Saved teams, locations and universes, including local labels."""
    await require_record(session, Issue, issue_id)
    saved = (await subject_relationships.read(session, [issue_id]))[issue_id]
    return _page(page, [s for s in saved if not page.kind or s.kind == page.kind])


@router.get("/issues/{issue_id}/contents", openapi_extra=read.schema)
async def issue_contents(
    session: DbSession, issue_id: RecordId, page: Annotated[ContentsPage, Query()]
) -> PaginatedResponse[ContentEntry]:
    """Verified provider entries with their own credits, appearances and references."""
    issue = await require_record(session, Issue, issue_id)
    query = await api_contents.occurrences(session, issue, page.kind)
    rows, total = await select_page(session, query, page)
    return page.result(await api_contents.expand(session, issue_id, rows), total)


@router.get("/issues/{issue_id}/variants", openapi_extra=read.schema)
async def issue_variants(
    session: DbSession, issue_id: RecordId, page: Annotated[Page, Query()]
) -> PaginatedResponse[CatalogCover]:
    """Current cover catalog, including Cover A and reprints, independent of ownership."""
    await require_record(session, Issue, issue_id)
    return _page(page, await api_relationships.variants(session, issue_id))


@router.get("/issues/{issue_id}/ownership", openapi_extra=read.schema)
async def issue_ownership(
    session: DbSession, issue_id: RecordId, page: Annotated[Page, Query()]
) -> PaginatedResponse[DigitalCopy]:
    """Registered digital copies and each copy's current manual cover decision."""
    await require_record(session, Issue, issue_id)
    return _page(page, await api_relationships.ownership(session, issue_id))


@router.get("/creators/{profile_id}", openapi_extra=read.schema)
async def get_creator(session: DbSession, profile_id: RecordId) -> CreatorDetail:
    return await api_relationships.creator(session, profile_id)


@router.get("/characters/{character_id}", openapi_extra=read.schema)
async def get_character(session: DbSession, character_id: RecordId) -> CharacterDetail:
    return await api_relationships.character(session, character_id)


@router.get("/subjects/{subject_id}", openapi_extra=read.schema)
async def get_subject(session: DbSession, subject_id: RecordId) -> SubjectDetail:
    return await api_relationships.subject(session, subject_id)


@router.get("/creators/{profile_id}/issues", openapi_extra=read.schema)
async def creator_library_issues(
    session: DbSession, profile_id: RecordId, page: Annotated[RolePage, Query()]
) -> PaginatedResponse[CreatorIssue]:
    try:
        result = await creator_issues.list_issues(
            session, profile_id, library=True, role=page.role, limit=page.limit, offset=page.offset
        )
    except ValueError as exc:
        raise metadata_conflict() from exc
    if result is None:
        raise NotFoundError("Creator", profile_id)
    return page.result([CreatorIssue.model_validate(item) for item in result.items], result.total)


@router.get("/characters/{character_id}/issues", openapi_extra=read.schema)
async def character_library_issues(
    session: DbSession, character_id: RecordId, page: Annotated[RolePage, Query()]
) -> PaginatedResponse[CharacterIssue]:
    result = await character_issues.list_issues(
        session,
        character_id,
        library=True,
        include_supplemental=False,
        role=page.role,
        limit=page.limit,
        offset=page.offset,
    )
    if result is None:
        raise NotFoundError("Character", character_id)
    return page.result([CharacterIssue.model_validate(item) for item in result.items], result.total)


@router.get("/subjects/{subject_id}/issues", openapi_extra=read.schema)
async def subject_library_issues(
    session: DbSession, subject_id: RecordId, page: Annotated[Page, Query()]
) -> PaginatedResponse[SubjectIssue]:
    result = await subject_relationships.list_issues(
        session, subject_id, limit=page.limit, offset=page.offset
    )
    if result is None:
        raise NotFoundError("Subject", subject_id)
    return page.result([SubjectIssue.model_validate(item) for item in result.items], result.total)
