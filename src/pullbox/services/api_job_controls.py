"""Confirm one workflow action against its current owner and progress checkpoint."""

import hashlib
import json

from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.exceptions import PullboxError
from pullbox.models.operation_progress import OperationProgress, OperationProgressType
from pullbox.schemas.api_metadata import (
    ControlApproval,
    ControlPreview,
    MetadataControl,
    MetadataRun,
    Workflow,
)
from pullbox.services import api_workflows as runs
from pullbox.services.api_activity import controls
from pullbox.services.auth_service import ApiPrincipal
from pullbox.utilities.job_queue_state import lock_utility_writes
from pullbox.utilities.models import UtilityJob


def _changed() -> PullboxError:
    return PullboxError(
        "Reload the job and preview the action again.", "UTILITY_CONTROL_CHANGED", 409
    )


def _effect(job: MetadataRun, request: MetadataControl) -> str:
    if request.action == "pause":
        return "Pause after current work reaches a safe stopping point."
    if request.action == "cancel":
        return "Cancel pending work. Already completed changes will not be rolled back."
    if job.operation == "preview":
        return "Requeue this preview. No proposed changes will be applied."
    if job.workflow == "synchronize":
        return "Requeue synchronization and continue previously approved file writes."
    return "Requeue the approved library metadata changes. No comic files will be written."


async def review(
    db: AsyncSession, key: ApiPrincipal, workflow: Workflow, run_id: str, request: MetadataControl
) -> tuple[UtilityJob, ControlPreview]:
    confirming = isinstance(request, ControlApproval)
    if confirming:
        await lock_utility_writes(db)
    job = await runs.owned(db, key, workflow, run_id, lock=confirming)
    if request.action not in controls(job, key, workflow):
        raise _changed()
    # The revision also invalidates a review if the job returns to the same state.
    revision = select(OperationProgress.revision).where(
        OperationProgress.operation_type == OperationProgressType.UTILITY,
        OperationProgress.operation_key == run_id,
    )
    checkpoint = await db.scalar(revision.with_for_update() if confirming else revision)
    receipt = runs.summary(job, workflow)
    signer = URLSafeTimedSerializer(
        get_application_secret(),
        salt=f"api-v2-control:{key.user_id}:{key.key_id}:{workflow}:{run_id}:{request.action}",
    )
    evidence = (
        receipt.model_dump(mode="json"),
        checkpoint,
        job.config,
        job.job_type,
        job.paused_at,
        job.queue_position,
        job.warning_count,
        job.error_message,
    )
    digest = hashlib.sha256(
        json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    if isinstance(request, ControlApproval):
        try:
            if signer.loads(request.confirmation, max_age=600) != digest:
                raise _changed()
        except BadData as exc:
            raise _changed() from exc
        token = request.confirmation
    else:
        token = signer.dumps(digest)
    return job, ControlPreview(
        job=receipt, action=request.action, effect=_effect(receipt, request), confirmation=token
    )
