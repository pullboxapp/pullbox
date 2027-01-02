"""Local snapshots. Reading queue, history and reviews never polls a client."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import joinedload

from pullbox.api.deps import DbSession
from pullbox.api.v2.catalog import RecordId, read, select_page
from pullbox.api.v2.contracts import Page
from pullbox.core.exceptions import NotFoundError
from pullbox.core.partial_issue import needs_complete_copy
from pullbox.models.direct_acquisition import DirectAcquisitionAttempt
from pullbox.models.download import DownloadClientType, DownloadHistory
from pullbox.models.issue import Issue
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.models.search_log import SearchLog
from pullbox.schemas.api_acquisition import (
    DirectRecord,
    DownloadRecord,
    MatchPage,
    MatchRecord,
    SearchRecord,
)
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.schemas.publication import PublicationRead
from pullbox.services.download_history_classification import (
    DOWNLOAD_QUEUE_STATES,
    download_history_clause,
)
from pullbox.services.history_identity import download_publications, issue_publications
from pullbox.services.issue_acquisition import (
    intervention_review_reason_codes,
    is_intervention_recovery,
)
from pullbox.services.submission_guard import recovery_status
from pullbox.services.submission_history import recovery_events

router = APIRouter(dependencies=[Depends(read)])
_downloads = select(DownloadHistory).options(
    joinedload(DownloadHistory.issue).joinedload(Issue.series)
)
_matches = select(PendingMatch).options(joinedload(PendingMatch.issue).joinedload(Issue.series))


@router.get("/search/history", openapi_extra=read.schema)
async def search_history(
    session: DbSession, page: Annotated[Page, Query()]
) -> PaginatedResponse[SearchRecord]:
    query = select(SearchLog).order_by(SearchLog.created_at.desc(), SearchLog.id.desc())
    rows, total = await select_page(session, query, page)
    # Historical issue designations and editions are snapshots, not today's catalog.
    return page.result(
        [
            SearchRecord(
                id=row.id,
                issue_id=row.issue_id,
                series_title=row.series_title,
                issue_number_text=row.issue_number_text,
                publication=(row.details or {}).get("publication"),
                search_type=row.search_type,
                created_at=row.created_at,
                results_found=row.results_found,
                results_grabbed=row.results_grabbed,
                results_queued=row.results_queued,
                results_rejected=row.results_rejected,
                results_blocklisted=row.results_blocklisted,
                best_confidence=row.best_confidence,
            )
            for row in rows
        ],
        total,
    )


async def download_records(session: DbSession, rows: list[DownloadHistory]) -> list[DownloadRecord]:
    publications = await download_publications(session, rows)
    return [
        DownloadRecord(
            id=row.id,
            issue_id=row.issue_id,
            series_title=row.issue.series.title,
            issue_number_text=row.issue.effective_issue_number_text,
            publication=publications.get(row.issue_id),
            title=row.title,
            state=row.state,
            cancelled=row.cancelled,
            client=row.download_client,
            protocol=row.protocol,
            size_bytes=row.file_size,
            created_at=row.created_at,
            updated_at=row.updated_at,
            recovery=recovery_status(row),
            recovery_history=recovery_events(row),
        )
        for row in rows
    ]


@router.get("/downloads/queue", openapi_extra=read.schema)
async def download_queue(
    session: DbSession, page: Annotated[Page, Query()]
) -> PaginatedResponse[DownloadRecord]:
    query = _downloads.where(DownloadHistory.state.in_(DOWNLOAD_QUEUE_STATES)).order_by(
        DownloadHistory.created_at.desc(), DownloadHistory.id.desc()
    )
    rows, total = await select_page(session, query, page)
    return page.result(await download_records(session, rows), total)


@router.get("/downloads/history", openapi_extra=read.schema)
async def download_history(
    session: DbSession, page: Annotated[Page, Query()]
) -> PaginatedResponse[DownloadRecord]:
    query = _downloads.where(download_history_clause()).order_by(
        DownloadHistory.updated_at.desc(), DownloadHistory.id.desc()
    )
    rows, total = await select_page(session, query, page)
    return page.result(await download_records(session, rows), total)


@router.get("/downloads/direct/{attempt_id}", openapi_extra=read.schema)
async def direct_attempt(session: DbSession, attempt_id: RecordId) -> DirectRecord:
    row = await session.get(DirectAcquisitionAttempt, attempt_id)
    if not row:
        raise NotFoundError("Direct acquisition", attempt_id)
    return DirectRecord.model_validate(row, from_attributes=True)


@router.get("/downloads/{download_id}", openapi_extra=read.schema)
async def download(session: DbSession, download_id: RecordId) -> DownloadRecord:
    row = await session.scalar(_downloads.where(DownloadHistory.id == download_id))
    if not row:
        raise NotFoundError("Download", download_id)
    return (await download_records(session, [row]))[0]


def match_record(row: PendingMatch, publication: PublicationRead | None) -> MatchRecord:
    details = row.match_details or {}
    source = details.get("source_kind", "indexer")
    hold = details.get("submission_hold")
    download_id = hold.get("download_id") if isinstance(hold, dict) else details.get("download_id")
    recovery = (
        hold is not None
        or source == "client_file"
        or is_intervention_recovery(details)
        or bool(details.get("failure_class"))
        or needs_complete_copy(details, row.release_title)
    )
    actionable = (
        not recovery
        and row.status == PendingMatchStatus.PENDING
        and source in ("indexer", "direct", "dc")
    )
    if source == "client_file" and details.get("provider_name") == DownloadClientType.AIRDCPP:
        source = "dc"
    return MatchRecord(
        id=row.id,
        issue_id=row.issue_id,
        series_title=row.issue.series.title,
        issue_number_text=row.issue.effective_issue_number_text,
        publication=publication,
        title=row.release_title,
        status=row.status,
        confidence=row.confidence,
        size_bytes=row.file_size,
        protocol=source
        if source in ("dc", "direct")
        else ("torrent" if row.is_torrent else "usenet"),
        reasons=intervention_review_reason_codes(details),
        created_at=row.created_at,
        recovery=recovery,
        download_id=download_id if type(download_id) is int else None,
        actions=["approve", "reject", "blocklist"] if actionable else [],
    )


async def load_match(session: DbSession, match_id: int) -> PendingMatch:
    row = await session.scalar(
        _matches.where(PendingMatch.id == match_id).execution_options(populate_existing=True)
    )
    if not row:
        raise NotFoundError("Intervention match", match_id)
    return row


@router.get("/intervention", openapi_extra=read.schema)
async def intervention(
    session: DbSession, page: Annotated[MatchPage, Query()]
) -> PaginatedResponse[MatchRecord]:
    query = _matches.order_by(PendingMatch.created_at.desc(), PendingMatch.id.desc())
    if page.status:
        query = query.where(PendingMatch.status == page.status)
    rows, total = await select_page(session, query, page)
    publications = await issue_publications(session, [row.issue for row in rows])
    return page.result([match_record(row, publications.get(row.issue_id)) for row in rows], total)


@router.get("/intervention/{match_id}", openapi_extra=read.schema)
async def intervention_match(session: DbSession, match_id: RecordId) -> MatchRecord:
    row = await load_match(session, match_id)
    return match_record(row, (await issue_publications(session, [row.issue])).get(row.issue_id))
