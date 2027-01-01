"""API v2 import review decisions, never import execution."""

from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, Response
from sqlalchemy.exc import IntegrityError

from pullbox.api.deps import DbSession
from pullbox.api.v2.access import Require
from pullbox.api.v2.catalog import RecordId
from pullbox.core.api_keys import ApiScope
from pullbox.core.exceptions import ValidationError
from pullbox.schemas.api_imports import ConfirmReview, ImportRecord, ImportReview, ReviewRequest
from pullbox.services import api_import_review as review
from pullbox.services.api_imports import job_records, require_job
from pullbox.services.auth_service import ApiPrincipal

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
        arc_id=body.arc_id,
        actor=key.user_id,
    )
    return (await job_records(session, [await require_job(session, job_id)]))[0]
