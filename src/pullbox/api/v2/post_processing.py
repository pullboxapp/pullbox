"""Reviewed post-processing commands. These never submit transfers."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from pullbox.api.deps import DbSession
from pullbox.api.v1 import intervention_metadata
from pullbox.api.v2.access import Require
from pullbox.api.v2.catalog import RecordId
from pullbox.api.v2.post_processing_reads import snapshot_for
from pullbox.core.api_keys import ApiScope
from pullbox.core.exceptions import ConfigurationError, PullboxError, ValidationError
from pullbox.core.file_safety import get_archive_size_limit_bytes
from pullbox.models.download import DownloadClientType, DownloadHistory
from pullbox.schemas.api_post_processing import (
    ProcessingConfirmation,
    ProcessingOutcome,
    ProcessingRequest,
    ProcessingReview,
    RecoveryConfirmation,
    RecoveryRequest,
)
from pullbox.services import api_post_processing as processing
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.download_publication_recovery import finish_download_publication
from pullbox.services.intervention_policy import InterventionConflictError
from pullbox.services.intervention_service import InterventionService
from pullbox.services.library_mutation_coordination import lock_file_mutation_admission
from pullbox.services.post_processing_metadata_review import queue_download_metadata_review
from pullbox.services.post_processing_recovery import dismiss_recovery, queue_retained_processing
from pullbox.services.post_processing_size_approval import queue_approved_post_processing
from pullbox.tasks.download_post_processing_sources import DiscoveryReviewError
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation

router = APIRouter(prefix="/post-processing")
recover = Require(ApiScope.READ, ApiScope.ACQUISITION, ApiScope.LIBRARY)
files = Require(*recover.scopes, ApiScope.METADATA)
Operator = Annotated[ApiPrincipal, Depends(recover)]
Writer = Annotated[ApiPrincipal, Depends(files)]


@contextmanager
def _review_errors() -> Iterator[None]:
    try:
        yield
    except (
        ValueError,
        OSError,
        ConfigurationError,
        DiscoveryReviewError,
        ValidationError,
        IntegrityError,
        InterventionConflictError,
    ) as exc:
        raise PullboxError(
            "The recovery, file or metadata could not be verified. "
            "Review Post-Processing History again.",
            "PROCESSING_CONFLICT",
            409,
        ) from exc


async def _lock_download(session: DbSession, did: int) -> None:
    # Take a writer lock on both SQLite and PostgreSQL without advancing the revision.
    await session.execute(
        update(DownloadHistory)
        .where(DownloadHistory.id == did)
        .values(updated_at=DownloadHistory.updated_at)
    )


async def _preview(
    session: DbSession,
    did: int,
    key: ApiPrincipal,
    body: RecoveryRequest | ProcessingRequest,
    response: Response,
) -> ProcessingReview:
    response.headers["Cache-Control"] = "no-store"
    # Finish key usage accounting before archive services require a clean session.
    await session.commit()
    with _review_errors():
        snapshot = await snapshot_for(session, did)
        return (
            await processing.prepare(session, snapshot.download, snapshot.record, key, body)
        ).review


@router.post("/{download_id}/recovery/preview", openapi_extra=recover.schema)
async def preview_recovery(
    session: DbSession,
    download_id: RecordId,
    key: Operator,
    body: RecoveryRequest,
    response: Response,
) -> ProcessingReview:
    return await _preview(session, download_id, key, body, response)


@router.post("/{download_id}/files/preview", openapi_extra=files.schema)
async def preview_processing_file(
    session: DbSession,
    download_id: RecordId,
    key: Writer,
    body: ProcessingRequest,
    response: Response,
) -> ProcessingReview:
    return await _preview(session, download_id, key, body, response)


@router.post("/{download_id}/recovery/confirm", openapi_extra=recover.schema)
async def confirm_recovery(
    session: DbSession, download_id: RecordId, key: Operator, body: RecoveryConfirmation
) -> ProcessingOutcome:
    await session.commit()
    with _review_errors():
        if body.action == "dismiss":
            await _lock_download(session, download_id)
        snapshot = await snapshot_for(session, download_id)
        await processing.prepare(
            session, snapshot.download, snapshot.record, key, body, body.confirmation
        )
        pending_id = snapshot.record.intervention_id
        if body.action == "finish":
            await finish_download_publication(session, download_id)
        elif snapshot.download.download_client == DownloadClientType.DIRECT and pending_id:
            await InterventionService().reject_match(session, pending_id)
        else:
            await dismiss_recovery(session, download_id, pending_id=pending_id)
        await session.commit()
        return ProcessingOutcome(
            download_id=download_id, state="imported" if body.action == "finish" else "dismissed"
        )


@router.post("/{download_id}/files/confirm", status_code=202, openapi_extra=files.schema)
async def confirm_processing_file(
    session: DbSession,
    download_id: RecordId,
    key: Writer,
    body: ProcessingConfirmation,
    request: Request,
) -> ProcessingOutcome:
    from pullbox.tasks import download_task

    await session.commit()
    with _review_errors():
        snapshot = await snapshot_for(session, download_id)
        row = snapshot.download
        plan = await processing.prepare(session, row, snapshot.record, key, body, body.confirmation)
        if body.confirm_size != plan.review.requires_size_approval:
            raise ValueError("Size approval does not match the preview")

        async def authorize() -> None:
            # Inspection can end the read transaction. Revalidate under admission before enqueue.
            await lock_file_mutation_admission(session)
            await _lock_download(session, download_id)
            current = await snapshot_for(session, download_id)
            if (
                await processing.revision(session, current.download, current.record)
                != plan.revision
            ):
                raise ValueError("Download changed")
            if await files(session, request.headers.get("X-API-Key")) != key:
                raise ValueError("Operator changed")
            if (
                plan.review.limit_bytes is not None
                and await get_archive_size_limit_bytes(session) != plan.review.limit_bytes
            ):
                raise ValueError("Archive size limit changed")
            await ensure_no_active_import_file_mutation(session)

        if plan.direct:
            await authorize()
            job = await intervention_metadata.queue_prepared(
                session,
                plan.direct.owner.pending_id,
                intervention_metadata.RecoveryApproval(
                    choices=body.choices, review_key=plan.direct.preview.review_key
                ),
                plan.direct,
                f"api-key:{key.key_id}",
            )
            return ProcessingOutcome(download_id=download_id, state="queued", job_id=job["job_id"])
        if plan.metadata:
            await queue_download_metadata_review(
                session, row, plan.metadata, before_queue=authorize
            )
        elif plan.archive:
            await queue_approved_post_processing(
                session, row, expected=plan.archive, before_queue=authorize
            )
        elif body.action == "retry":
            await authorize()
            if not await queue_retained_processing(session, row):
                raise ValueError("Stale recovery")
        else:
            raise ValueError("No reviewed file")
        await session.commit()
        download_task._trigger_process_completed_now()
        return ProcessingOutcome(download_id=download_id, state="queued")
