"""API v2 import selection and separately approved execution."""

from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, Response
from sqlalchemy.exc import IntegrityError

from pullbox.api.deps import DbSession
from pullbox.api.v2.access import Require
from pullbox.api.v2.catalog import RecordId
from pullbox.api.v2.contracts import Input
from pullbox.api.v2.metadata_workflows import Publisher, publish
from pullbox.core.api_keys import ApiScope
from pullbox.core.exceptions import ConfigurationError, ValidationError
from pullbox.core.file_safety import FileSafetyError
from pullbox.schemas.api_imports import (
    ConfirmExecution,
    ConfirmFollowUpIssue,
    ConfirmFollowUpSeries,
    ConfirmRecovery,
    ConfirmReview,
    FileOutcome,
    FileRecord,
    FollowUpIssueRequest,
    FollowUpSeriesRequest,
    ImportControlPreview,
    ImportExecution,
    ImportRecord,
    ImportReview,
    RecoveryPreview,
    ReviewRequest,
    SeriesRecord,
)
from pullbox.schemas.api_metadata import ControlApproval, MetadataControl
from pullbox.services import api_import_activity as activity
from pullbox.services import api_import_controls as controls
from pullbox.services import api_import_execution as execution
from pullbox.services import api_import_follow_up as recovery
from pullbox.services import api_import_recovery as staged
from pullbox.services import api_import_review as review
from pullbox.services.api_imports import job_records, require_job
from pullbox.services.auth_service import ApiPrincipal
from pullbox.tasks import import_task

router = APIRouter(prefix="/imports")
decide = Require(ApiScope.READ, ApiScope.LIBRARY)
Reviewer = Annotated[ApiPrincipal, Depends(decide)]
logger = structlog.get_logger(__name__)


@router.post("/{job_id}/preview", openapi_extra=decide.schema)
async def preview_import_review(
    job_id: RecordId, session: DbSession, body: ReviewRequest, key: Reviewer, response: Response
) -> ImportReview:
    response.headers["Cache-Control"] = "no-store"
    return await review.preview(session, job_id, key, body)


@router.post("/{job_id}/confirm", openapi_extra=decide.schema)
async def confirm_import_review(
    job_id: RecordId, session: DbSession, body: ConfirmReview, key: Reviewer
) -> ImportRecord:
    try:
        await review.apply(session, job_id, key, body)
        await session.commit()
    except (ValidationError, IntegrityError) as exc:
        await session.rollback()
        logger.info(
            "import_api_review_blocked",
            job_id=job_id,
            action=body.action,
            reason=type(exc).__name__,
        )
        raise review.conflict() from exc
    logger.info(
        "import_api_review_applied",
        job_id=job_id,
        action=body.action,
        series_id=body.series_id,
        file_id=body.file_id,
        library_series_id=body.library_series_id,
        library_issue_id=body.library_issue_id,
        arc_id=body.arc_id,
        actor=key.user_id,
    )
    return (await job_records(session, [await require_job(session, job_id)]))[0]


@router.post("/{job_id}/follow-up/series/{series_id}/preview", openapi_extra=decide.schema)
async def preview_import_follow_up_series(
    job_id: RecordId,
    series_id: RecordId,
    session: DbSession,
    body: FollowUpSeriesRequest,
    key: Reviewer,
    response: Response,
) -> ImportReview:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await recovery.preview_series(session, job_id, series_id, key, body)
    except ValidationError as exc:
        raise review.conflict() from exc


@router.post("/{job_id}/follow-up/series/{series_id}/confirm", openapi_extra=decide.schema)
async def confirm_import_follow_up_series(
    job_id: RecordId,
    series_id: RecordId,
    session: DbSession,
    body: ConfirmFollowUpSeries,
    key: Reviewer,
    response: Response,
) -> SeriesRecord:
    response.headers["Cache-Control"] = "no-store"
    try:
        result = await recovery.confirm_series(session, job_id, series_id, key, body)
        await session.commit()
    except (ValidationError, IntegrityError) as exc:
        await session.rollback()
        raise review.conflict() from exc
    logger.info(
        "import_api_follow_up_series_confirmed",
        job_id=job_id,
        series_id=series_id,
        library_series_id=body.library_series_id,
        actor=key.user_id,
    )
    return result


@router.post("/{job_id}/follow-up/files/{file_id}/preview", openapi_extra=decide.schema)
async def preview_import_follow_up_issue(
    job_id: RecordId,
    file_id: RecordId,
    session: DbSession,
    body: FollowUpIssueRequest,
    key: Reviewer,
    response: Response,
) -> ImportReview:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await recovery.preview_issue(session, job_id, file_id, key, body)
    except ValidationError as exc:
        raise review.conflict() from exc


@router.post("/{job_id}/follow-up/files/{file_id}/confirm", openapi_extra=decide.schema)
async def confirm_import_follow_up_issue(
    job_id: RecordId,
    file_id: RecordId,
    session: DbSession,
    body: ConfirmFollowUpIssue,
    key: Reviewer,
    response: Response,
) -> FileRecord:
    response.headers["Cache-Control"] = "no-store"
    try:
        result = await recovery.confirm_issue(session, job_id, file_id, key, body)
        await session.commit()
    except (ValidationError, IntegrityError) as exc:
        await session.rollback()
        raise review.conflict() from exc
    logger.info(
        "import_api_follow_up_issue_confirmed",
        job_id=job_id,
        file_id=file_id,
        library_issue_id=body.library_issue_id,
        actor=key.user_id,
    )
    return result


@router.post("/{job_id}/follow-up/files/{file_id}/recover/preview", openapi_extra=publish.schema)
async def preview_import_recovery(
    job_id: RecordId,
    file_id: RecordId,
    session: DbSession,
    body: Input,
    key: Publisher,
    response: Response,
) -> RecoveryPreview:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await staged.preview(session, job_id, file_id, key)
    except (ConfigurationError, ValidationError, FileSafetyError, OSError, ValueError) as exc:
        raise review.conflict() from exc


@router.post("/{job_id}/follow-up/files/{file_id}/recover/confirm", openapi_extra=publish.schema)
async def confirm_import_recovery(
    job_id: RecordId,
    file_id: RecordId,
    session: DbSession,
    body: ConfirmRecovery,
    key: Publisher,
    response: Response,
) -> FileOutcome:
    response.headers["Cache-Control"] = "no-store"
    try:
        await staged.confirm(session, job_id, file_id, key, body)
        await session.commit()
    except (
        ConfigurationError,
        ValidationError,
        IntegrityError,
        FileSafetyError,
        OSError,
        ValueError,
    ) as exc:
        await session.rollback()
        logger.info(
            "import_api_recovery_blocked", job_id=job_id, file_id=file_id, reason=type(exc).__name__
        )
        raise review.conflict() from exc
    result = await activity.outcome(session, await require_job(session, job_id), file_id)
    logger.info(
        "import_api_recovery_confirmed",
        job_id=job_id,
        file_id=file_id,
        actor=key.user_id,
        issue_id=body.library_issue_id,
        status=result.file.status,
    )
    return result


@router.post("/{job_id}/execute/preview", openapi_extra=publish.schema)
async def preview_import_execution(
    job_id: RecordId, session: DbSession, body: Input, key: Publisher, response: Response
) -> ImportExecution:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await execution.review_execution(session, job_id, key)
    except (ConfigurationError, ValidationError, OSError, ValueError) as exc:
        raise review.conflict() from exc


@router.post("/{job_id}/execute/confirm", openapi_extra=publish.schema, status_code=202)
async def confirm_import_execution(
    job_id: RecordId, session: DbSession, body: ConfirmExecution, key: Publisher
) -> ImportRecord:
    try:
        plan = await execution.review_execution(session, job_id, key, body)
        result = (await controls.records(session, [await require_job(session, job_id)], key))[0]
        await session.commit()
    except (ConfigurationError, ValidationError, IntegrityError, OSError, ValueError) as exc:
        await session.rollback()
        logger.info("import_api_execution_blocked", job_id=job_id, reason=type(exc).__name__)
        raise review.conflict() from exc
    logger.info(
        "import_api_execution_confirmed",
        job_id=job_id,
        actor=key.user_id,
        file_count=len(plan.file_ids),
        handling=plan.handling,
    )
    import_task.trigger_import_execute(job_id)
    return result


@router.post("/{job_id}/control/preview", openapi_extra=publish.schema)
async def preview_import_control(
    job_id: RecordId, session: DbSession, body: MetadataControl, key: Publisher, response: Response
) -> ImportControlPreview:
    response.headers["Cache-Control"] = "no-store"
    try:
        _, preview = await controls.review(session, job_id, key, body)
    except (ConfigurationError, ValidationError, OSError, ValueError) as exc:
        raise review.conflict() from exc
    return preview


@router.post("/{job_id}/control", openapi_extra=publish.schema)
async def confirm_import_control(
    job_id: RecordId, session: DbSession, body: ControlApproval, key: Publisher
) -> ImportRecord:
    try:
        job = await controls.apply(session, job_id, key, body)
        await import_task.commit_import_control(session, job)
    except (ConfigurationError, ValidationError, IntegrityError, OSError, ValueError) as exc:
        await session.rollback()
        logger.info(
            "import_api_control_blocked",
            job_id=job_id,
            action=body.action,
            reason=type(exc).__name__,
        )
        raise review.conflict() from exc
    logger.info("import_api_control_applied", job_id=job_id, action=body.action, actor=key.user_id)
    if body.action == "resume":
        import_task.trigger_import_resume(job_id)
    await session.refresh(job)
    return (await controls.records(session, [job], key))[0]
