"""Explicit, independent approvals for Refresh, Reconcile and Synchronize."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import Field
from sqlalchemy.exc import IntegrityError

from pullbox.api.deps import DbSession
from pullbox.api.v2.access import Require
from pullbox.api.v2.catalog_edits import write
from pullbox.api.v2.contracts import Input
from pullbox.core.api_keys import ApiScope
from pullbox.core.exceptions import PullboxError, ValidationError
from pullbox.schemas.api_metadata import (
    ControlApproval,
    ControlPreview,
    MetadataControl,
    MetadataPage,
    MetadataRun,
    ReconcilePreview,
    ReconciliationReceipt,
    ReconciliationRow,
    RefreshApproval,
    RefreshPreview,
    RefreshReport,
    ReviewDecision,
    ReviewPage,
    RunId,
    SynchronizationRow,
    SyncPreview,
    Workflow,
    WriteSelection,
)
from pullbox.services import api_job_controls
from pullbox.services import api_workflows as runs
from pullbox.services import enrichment_jobs as refresh
from pullbox.services import library_sync as sync
from pullbox.services import metadata_conflicts as reconcile
from pullbox.services.auth_service import ApiPrincipal
from pullbox.utilities import router as utilities
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import UtilityJob

router = APIRouter(prefix="/metadata")
publish = Require(ApiScope.READ, ApiScope.METADATA, ApiScope.LIBRARY)
Editor = Annotated[ApiPrincipal, Depends(write)]
Publisher = Annotated[ApiPrincipal, Depends(publish)]


def _queue() -> JobQueueManager:
    try:
        return utilities._get_manager()
    except RuntimeError as exc:
        raise PullboxError("The utility queue is unavailable.", "QUEUE_UNAVAILABLE", 503) from exc


@contextmanager
def _review() -> Iterator[None]:
    try:
        yield
    except (ValueError, ValidationError, IntegrityError, OSError) as exc:
        raise PullboxError(
            "The selection, job or evidence changed. Review the latest results.",
            "METADATA_CONFLICT",
            409,
        ) from exc


async def _submit(db: DbSession, job: UtilityJob, workflow: Workflow) -> MetadataRun:
    mgr = _queue()
    receipt = runs.summary(job, workflow)
    await db.commit()
    utilities._schedule_dispatch(mgr)
    return receipt


class RefreshPage(Input):
    page: int = Field(default=1, ge=1, le=2**31 - 1)
    result: refresh.ResultFilter = "all"


@router.post("/refresh/preview", status_code=202, openapi_extra=write.schema)
async def preview_refresh(session: DbSession, key: Editor, body: RefreshPreview) -> MetadataRun:
    """Queue a preview, defaulting to missing values and local or cached evidence."""
    with _review():
        job = await runs.start_refresh(session, _queue(), key, body)
        return await _submit(session, job, "refresh")


@router.get("/refresh/{run_id}", openapi_extra=write.schema)
async def refresh_results(
    session: DbSession, key: Editor, run_id: RunId, query: Annotated[RefreshPage, Query()]
) -> RefreshReport:
    with _review():
        job = await runs.owned(session, key, "refresh", run_id)
        return await runs.refresh_report(session, job, query.page, query.result)


@router.post("/refresh/{run_id}/apply", status_code=202, openapi_extra=write.schema)
async def apply_refresh(
    session: DbSession, key: Editor, run_id: RunId, body: RefreshApproval
) -> MetadataRun:
    """Apply the complete reviewed set to the library only, not just the visible page."""
    with _review():
        source = await runs.owned(session, key, "refresh", run_id)
        job = await refresh.queue_apply(
            session, _queue(), source, body.confirmation, runs.actor(key)
        )
        # Idempotent replays return the original job, never adopt a browser approval.
        await runs.owned(session, key, "refresh", job.id)
        return await _submit(session, job, "refresh")


@router.post("/reconcile/preview", status_code=202, openapi_extra=write.schema)
async def preview_reconciliation(
    session: DbSession, key: Editor, body: ReconcilePreview
) -> MetadataRun:
    """Inspect managed records or just those accepted by a completed Refresh."""
    with _review():
        if body.refresh_run:
            await runs.owned(session, key, "refresh", body.refresh_run)
            job = await reconcile.from_refresh(
                session, key.user_id, runs.actor(key), body.refresh_run
            )
        else:
            job = await reconcile.CONFLICTS.enqueue(
                session, key.user_id, runs.actor(key), body.query
            )
        return await _submit(session, runs.bind(job, key), "reconcile")


@router.get("/reconcile/{run_id}", openapi_extra=write.schema)
async def reconciliation_results(
    session: DbSession, key: Editor, run_id: RunId, query: Annotated[ReviewPage, Query()]
) -> MetadataPage[ReconciliationRow]:
    with _review():
        job = await runs.owned(session, key, "reconcile", run_id)
        return await runs.review_report(session, key, job, query)


@router.post("/reconcile/{run_id}/resolve", openapi_extra=write.schema)
async def resolve_record(
    request: Request, session: DbSession, key: Editor, run_id: RunId, body: ReviewDecision
) -> ReconciliationReceipt:
    """Save only the selected decisions on one issue. No file is written."""
    with _review():
        await runs.owned(session, key, "reconcile", run_id)
        page, target = await reconcile.resolve(
            session,
            key.user_id,
            run_id,
            body.confirmation,
            body.selected,
            page=body.page,
            result=body.result,
        )
        # Archive inspection released the original transaction.
        await write(session, request.headers.get("X-API-Key"))
        return ReconciliationReceipt(page=page, issue_id=target)


@router.post("/synchronize/preview", status_code=202, openapi_extra=write.schema)
async def preview_synchronization(
    session: DbSession, key: Editor, body: SyncPreview
) -> MetadataRun:
    """Create a separate file plan. Prior library decisions are not approval to write."""
    with _review():
        if body.refresh_run:
            await runs.owned(session, key, "refresh", body.refresh_run)
        if body.reconcile_run:
            await runs.owned(session, key, "reconcile", body.reconcile_run)
        job = await sync.enqueue(
            session,
            key.user_id,
            runs.actor(key),
            body.query,
            destination=body.destination,
            refresh_run=body.refresh_run,
            reconcile_run=body.reconcile_run,
        )
        return await _submit(session, runs.bind(job, key), "synchronize")


@router.get("/synchronize/{run_id}", openapi_extra=write.schema)
async def synchronization_results(
    session: DbSession, key: Editor, run_id: RunId, query: Annotated[ReviewPage, Query()]
) -> MetadataPage[SynchronizationRow]:
    with _review():
        job = await runs.owned(session, key, "synchronize", run_id)
        return await runs.sync_report(session, key, job, query)


@router.post("/synchronize/{run_id}/apply", status_code=202, openapi_extra=publish.schema)
async def write_selection(
    session: DbSession, key: Publisher, run_id: RunId, body: WriteSelection
) -> MetadataRun:
    """Queue only explicitly selected issue XML pairs and series.json targets."""
    with _review():
        await runs.owned(session, key, "synchronize", run_id)
        selected = [str(iid) for iid in body.issue_ids] + [str(-sid) for sid in body.series_ids]
        job = await sync.queue_writes(
            session,
            key.user_id,
            runs.actor(key),
            run_id,
            body.confirmation,
            selected,
            page=body.page,
            result=body.result,
        )
        return await _submit(session, job, "synchronize")


async def _preview_control(
    session: DbSession,
    key: ApiPrincipal,
    workflow: Workflow,
    run_id: str,
    body: MetadataControl,
    response: Response,
) -> ControlPreview:
    response.headers["Cache-Control"] = "no-store"
    with _review():
        _, preview = await api_job_controls.review(session, key, workflow, run_id, body)
        return preview


@router.post("/synchronize/{run_id}/control/preview", openapi_extra=publish.schema)
async def preview_sync_control(
    session: DbSession, key: Publisher, run_id: RunId, body: MetadataControl, response: Response
) -> ControlPreview:
    return await _preview_control(session, key, "synchronize", run_id, body, response)


@router.post("/refresh/{run_id}/control/preview", openapi_extra=write.schema)
async def preview_refresh_control(
    session: DbSession, key: Editor, run_id: RunId, body: MetadataControl, response: Response
) -> ControlPreview:
    return await _preview_control(session, key, "refresh", run_id, body, response)


@router.post("/reconcile/{run_id}/control/preview", openapi_extra=write.schema)
async def preview_reconcile_control(
    session: DbSession, key: Editor, run_id: RunId, body: MetadataControl, response: Response
) -> ControlPreview:
    return await _preview_control(session, key, "reconcile", run_id, body, response)


async def _control(
    session: DbSession, key: ApiPrincipal, workflow: Workflow, run_id: str, body: ControlApproval
) -> MetadataRun:
    with _review():
        job, _ = await api_job_controls.review(session, key, workflow, run_id, body)
        mgr = _queue()
        action = {"pause": mgr.pause_job, "resume": mgr.resume_job, "cancel": mgr.cancel_job}[
            body.action
        ]
        await action(session, job.id)
        return await _submit(session, job, workflow)


@router.post("/synchronize/{run_id}/control", openapi_extra=publish.schema)
async def control_sync(
    session: DbSession, key: Publisher, run_id: RunId, body: ControlApproval
) -> MetadataRun:
    return await _control(session, key, "synchronize", run_id, body)


@router.post("/refresh/{run_id}/control", openapi_extra=write.schema)
async def control_refresh(
    session: DbSession, key: Editor, run_id: RunId, body: ControlApproval
) -> MetadataRun:
    return await _control(session, key, "refresh", run_id, body)


@router.post("/reconcile/{run_id}/control", openapi_extra=write.schema)
async def control_reconcile(
    session: DbSession, key: Editor, run_id: RunId, body: ControlApproval
) -> MetadataRun:
    return await _control(session, key, "reconcile", run_id, body)
