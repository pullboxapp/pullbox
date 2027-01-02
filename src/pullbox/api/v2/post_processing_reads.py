"""Local queue state and exact recovery ownership. List reads never inspect files."""

from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.orm import joinedload

from pullbox.api.deps import DbSession
from pullbox.api.v2.acquisition_reads import download_records
from pullbox.api.v2.catalog import RecordId, read
from pullbox.core.exceptions import NotFoundError
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.issue import Issue
from pullbox.models.operation_progress import OperationProgress, OperationProgressType
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.models.series import Series
from pullbox.schemas.api_post_processing import (
    ProcessingHistoryPage,
    ProcessingPage,
    ProcessingProgress,
    ProcessingRecord,
)
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.services.download_history_classification import (
    pending_direct_metadata_reviews,
    post_processing_active_clause,
    post_processing_failure_clause,
    post_processing_history_clause,
    post_processing_success_clause,
)
from pullbox.services.download_publication_recovery import pending_download_publications
from pullbox.services.history_identity import history_match
from pullbox.services.issue_acquisition import acquiring, registered_file
from pullbox.services.post_processing_metadata_review import has_download_metadata_review
from pullbox.services.post_processing_recovery import (
    last_processing_reason,
    pending_file_review,
    registration_changed,
    retained_failure,
    retry_candidate,
)
from pullbox.services.post_processing_size_approval import size_approval_details

router = APIRouter(prefix="/post-processing", dependencies=[Depends(read)])


@dataclass
class Snapshot:
    download: DownloadHistory
    record: ProcessingRecord


async def _progress(session: DbSession, ids: list[str]) -> dict[str, ProcessingProgress]:
    if not ids:
        return {}
    rows = await session.scalars(
        select(OperationProgress).where(
            OperationProgress.operation_type == OperationProgressType.POST_PROCESSING,
            OperationProgress.operation_key.in_(ids),
        )
    )
    progress = {}
    for row in rows:
        if row.state.is_terminal:
            continue
        transfer = row.phase == "transferring_file"
        progress[row.operation_key] = ProcessingProgress(
            phase=row.phase,
            started_at=row.started_at or row.last_event_at,
            done_bytes=row.overall_current if transfer else None,
            total_bytes=row.overall_total if transfer else None,
            bytes_per_second=row.rate if transfer else None,
            eta_seconds=row.eta_seconds if transfer else None,
        )
    return progress


async def _reviews(session: DbSession, downloads: list[DownloadHistory]) -> dict[int, int]:
    opened = await pending_direct_metadata_reviews(session, downloads)
    clients = {
        (d.issue_id, f"pullbox-file://download/{d.id}"): d.id
        for d in downloads
        if d.state == DownloadState.FAILED and d.download_client != DownloadClientType.DIRECT
    }
    if clients:
        rows = await session.execute(
            select(
                PendingMatch.id,
                PendingMatch.issue_id,
                PendingMatch.download_url,
                PendingMatch.match_details,
            ).where(
                PendingMatch.status == PendingMatchStatus.PENDING,
                PendingMatch.download_url.in_([url for _, url in clients]),
            )
        )
        for mid, iid, url, details in rows:
            did = clients.get((iid, url))
            if (
                did
                and isinstance(details, dict)
                and details.get("source_kind") == "client_file"
                and type(details.get("download_id")) is int
                and details["download_id"] == did
            ):
                opened[did] = mid
    return opened


def _actions(
    snapshot: Snapshot, *, publication: bool, retained: bool, pending: bool, owned: bool, busy: bool
) -> None:
    row, report = snapshot.download, snapshot.record
    if report.result != "failed":
        return
    if last_processing_reason(row) == "dismissed":
        report.dismissed = True
        return
    if (
        row.imported_at
        or row.post_processing_claim_token is not None
        or row.post_processing_claimed_at is not None
        or row.submission_hold is not None
    ):
        report.attention = "held_or_claimed"
        return
    if publication:
        report.actions.append("finish")
        return
    if pending and not report.intervention_id:
        report.attention = "review_in_intervention"
        return
    if retained or pending:
        report.actions.append("dismiss")
    if busy or row.replace_existing_file:
        report.attention = "active_or_replacement"
        return
    if row.download_client == DownloadClientType.DIRECT:
        if report.intervention_id:
            report.actions.append("metadata")
        else:
            report.attention = "review_in_intervention"
        return
    if registration_changed(row, row.issue.library_file) or (not row.final_path and owned):
        report.attention = "registration_changed"
    elif size_approval_details(row):
        report.actions.append("allow_size")
    elif has_download_metadata_review(row):
        report.actions.append("metadata")
    elif retry_candidate(row):
        report.actions.append("retry")


async def snapshots(
    session: DbSession, page: ProcessingPage, *, download_id: int | None = None
) -> tuple[list[Snapshot], int]:
    d = DownloadHistory
    query = (
        select(d, pending_file_review(), retained_failure(session), registered_file(), acquiring())
        .join(d.issue)
        .join(Issue.series)
    )
    if download_id is not None:
        query = query.where(
            d.id == download_id, post_processing_active_clause() | post_processing_history_clause()
        )
    elif isinstance(page, ProcessingHistoryPage):
        criterion = {
            "all": post_processing_history_clause,
            "failed": post_processing_failure_clause,
            "imported": post_processing_success_clause,
        }[page.outcome]
        query = query.where(criterion()).order_by(
            func.coalesce(d.imported_at, d.completed_at, d.updated_at).desc(), d.id.desc()
        )
    else:
        query = query.where(post_processing_active_clause()).order_by(
            d.updated_at.desc(), d.id.desc()
        )
    if page.client:
        query = query.where(d.download_client == page.client)
    if page.q:
        query = query.where(
            history_match(
                page.q.strip(), Series.title, Issue.issue_number, Issue.issue_number_text, d.title
            )
        )
    total = (
        await session.scalar(
            select(func.count()).select_from(
                query.with_only_columns(d.id).order_by(None).subquery()
            )
        )
        if download_id is None
        else 1
    )
    rows = (
        (
            await session.execute(
                query.options(
                    joinedload(d.issue).joinedload(Issue.series),
                    joinedload(d.issue).joinedload(Issue.library_file),
                )
                .execution_options(populate_existing=True)
                .limit(page.limit)
                .offset(page.offset)
            )
        )
        .unique()
        .all()
    )
    downloads = [row[0] for row in rows]
    records = await download_records(session, downloads)
    publications = await pending_download_publications(session, downloads)
    opened = await _reviews(session, downloads)
    active = {
        str(row.id)
        for row in downloads
        if row.state == DownloadState.POST_PROCESSING
        or (row.state == DownloadState.COMPLETED and not row.imported_at)
    }
    progress = await _progress(session, list(active))
    result = []
    for (item, pending, retained, owned, busy), base in zip(rows, records, strict=True):
        report = ProcessingRecord(
            **base.model_dump(),
            completed_at=item.completed_at,
            imported_at=item.imported_at,
            result="active"
            if str(item.id) in active
            else "failed"
            if item.state == DownloadState.FAILED
            else "imported",
            intervention_id=opened.get(item.id),
            progress=progress.get(str(item.id)),
        )
        snapshot = Snapshot(item, report)
        _actions(
            snapshot,
            publication=item.id in publications,
            pending=pending,
            retained=retained,
            owned=owned,
            busy=busy,
        )
        result.append(snapshot)
    return result, total or 0


async def snapshot_for(session: DbSession, download_id: int) -> Snapshot:
    results, _ = await snapshots(session, ProcessingPage(), download_id=download_id)
    if not results:
        raise NotFoundError("Post-processing download", download_id)
    return results[0]


@router.get("/queue", openapi_extra=read.schema)
async def processing_queue(
    session: DbSession, page: Annotated[ProcessingPage, Query()]
) -> PaginatedResponse[ProcessingRecord]:
    rows, total = await snapshots(session, page)
    return page.result([row.record for row in rows], total)


@router.get("/history", openapi_extra=read.schema)
async def processing_history(
    session: DbSession, page: Annotated[ProcessingHistoryPage, Query()]
) -> PaginatedResponse[ProcessingRecord]:
    rows, total = await snapshots(session, page)
    return page.result([row.record for row in rows], total)


@router.get("/{download_id}", openapi_extra=read.schema)
async def processing_detail(session: DbSession, download_id: RecordId) -> ProcessingRecord:
    return (await snapshot_for(session, download_id)).record
