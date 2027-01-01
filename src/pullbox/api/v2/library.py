"""Database inventory and explicit file assignments. Never accept a filesystem path."""

from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import or_, select

from pullbox.api.deps import DbSession
from pullbox.api.v2.access import Require
from pullbox.api.v2.catalog import RecordId, read, select_page
from pullbox.api.v2.contracts import Page
from pullbox.core.api_keys import ApiScope
from pullbox.models.library import LibraryFile, LibraryRoot
from pullbox.schemas.api_library import (
    ConfirmMatch,
    FilePage,
    LibraryRecord,
    MatchPreview,
    MatchRequest,
    RootRecord,
)
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.services import api_library as library
from pullbox.services.auth_service import ApiPrincipal

router = APIRouter(prefix="/library")
decide = Require(ApiScope.READ, ApiScope.LIBRARY)
Reader = Annotated[ApiPrincipal, Depends(read)]
Reviewer = Annotated[ApiPrincipal, Depends(decide)]
logger = structlog.get_logger(__name__)


@router.get("/roots", openapi_extra=read.schema)
async def library_roots(
    session: DbSession, page: Annotated[Page, Query()], _reader: Reader
) -> PaginatedResponse[RootRecord]:
    roots, total = await select_page(session, select(LibraryRoot).order_by(LibraryRoot.id), page)
    return page.result([RootRecord.model_validate(root) for root in roots], total)


@router.get("/files", openapi_extra=read.schema)
async def library_files(
    session: DbSession, page: Annotated[FilePage, Query()], _reader: Reader
) -> PaginatedResponse[LibraryRecord]:
    query = select(LibraryFile)
    if page.root_id:
        query = query.where(LibraryFile.library_root_id == page.root_id)
    if page.issue_id:
        query = query.where(
            or_(LibraryFile.issue_id == page.issue_id, LibraryFile.copy_issue_id == page.issue_id)
        )
    if page.matched is not None:
        query = query.where(LibraryFile.is_matched if page.matched else ~LibraryFile.is_matched)
    if page.storage_mode:
        query = query.where(LibraryFile.storage_mode == page.storage_mode)
    if page.file_format:
        query = query.where(LibraryFile.file_format == page.file_format)
    if page.q:
        query = query.where(
            or_(
                LibraryFile.file_name.icontains(page.q, autoescape=True),
                LibraryFile.parsed_series.icontains(page.q, autoescape=True),
            )
        )
    files, total = await select_page(session, query.order_by(LibraryFile.id), page)
    return page.result(await library.records(session, files), total)


@router.get("/files/{file_id}", openapi_extra=read.schema)
async def library_file(session: DbSession, file_id: RecordId, _reader: Reader) -> LibraryRecord:
    file = await library.require_file(session, file_id)
    return (await library.records(session, [file]))[0]


@router.post("/files/{file_id}/match/preview", openapi_extra=decide.schema)
async def preview_library_match(
    session: DbSession, file_id: RecordId, body: MatchRequest, key: Reviewer, response: Response
) -> MatchPreview:
    response.headers["Cache-Control"] = "no-store"
    return await library.preview_match(session, file_id, body, key)


@router.post("/files/{file_id}/match/confirm", openapi_extra=decide.schema)
async def confirm_library_match(
    session: DbSession, file_id: RecordId, body: ConfirmMatch, key: Reviewer
) -> LibraryRecord:
    record = await library.confirm_match(session, file_id, body, key)
    await session.commit()
    logger.info(
        "library_match_confirmed", file_id=file_id, issue_id=body.issue_id, actor=key.user_id
    )
    return record
