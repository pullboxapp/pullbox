"""Proof and local state transitions for reviewed direct transfers."""

import asyncio
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox import config
from pullbox.core.exceptions import PullboxError
from pullbox.models.direct_acquisition import (
    DirectAcquisitionAttempt,
    DirectAcquisitionState,
    DirectArtifactAttempt,
    DirectArtifactFailureClass,
    DirectArtifactRouteKind,
    DirectArtifactState,
    DirectProviderConfig,
    DirectProviderState,
)
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.schemas.api_transfers import TransferAction, TransferEffect
from pullbox.services.api_acquisition import direct_evidence
from pullbox.services.blocklist_service import BlocklistService
from pullbox.services.direct_acquisition_plan import record_acquisition_plan
from pullbox.services.direct_acquisition_planner_service import direct_route_identity
from pullbox.services.direct_acquisition_state import (
    advance_acquisition_progress,
    reopen_terminal_acquisition_for_retry,
    transition_acquisition,
    transition_artifact,
)
from pullbox.services.direct_download_history_adapter import sync_direct_download_history


def _blocked() -> PullboxError:
    return PullboxError(
        "Review the original direct route, retained files and retry state in Downloads.",
        "TRANSFER_INELIGIBLE",
        409,
    )


@dataclass(frozen=True)
class DirectTransfer:
    attempt: DirectAcquisitionAttempt
    artifact: DirectArtifactAttempt
    effect: TransferEffect
    evidence: tuple[object, ...]


def _empty_workspace(attempt_id: int, artifact_id: int) -> bool:
    # Never prepare or clean a workspace to find out whether it contains a file.
    directory = Path(config.get_settings().data_dir)
    try:
        for part in (
            "direct-downloads",
            "quarantine",
            f"attempt-{attempt_id}",
            f"artifact-{artifact_id}",
        ):
            directory /= part
            if directory.is_symlink():
                return False
            directory.stat()
        return not any(directory.iterdir())
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _verify_route(attempt: DirectAcquisitionAttempt, artifact: DirectArtifactAttempt) -> None:
    plan = attempt.plan_snapshot
    routes = plan.get("artifacts")
    mappings = plan.get("route_sources")
    coverage = plan.get("coverage")
    if (
        not attempt.plan_revision
        or plan.get("schema_version") != 1
        or plan.get("provider_identity") != attempt.provider_identity
        or plan.get("provider_candidate_id") != attempt.provider_candidate_id
        or plan.get("selected_artifact_identity") != artifact.artifact_identity
        or not isinstance(coverage, dict)
        or coverage.get("complete") is not True
        or not coverage.get("requested")
        or coverage.get("requested") != attempt.requested_coverage.get("issue_numbers")
        or coverage.get("uncovered") != []
        or not isinstance(routes, list)
        or len(routes) != 1
        or not isinstance(routes[0], dict)
        or not isinstance(mappings, list)
        or len(mappings) != 1
        or not isinstance(mappings[0], dict)
        or attempt.candidate_snapshot.get("alternate_attempt_ids")
        or "safety_review" in plan
    ):
        raise _blocked()
    route, mapping = routes[0], mappings[0]
    source, mirror = mapping.get("provider_artifact_id"), mapping.get("mirror_id")
    if (
        route.get("artifact_identity") != artifact.artifact_identity
        or route.get("eligible") is not True
        or route.get("route_kind") != artifact.route_kind.value
        or route.get("host_kind") != artifact.host_kind.value
        or route.get("expected_size") != artifact.expected_size
        or mapping.get("route_identity") != artifact.artifact_identity
        or not isinstance(source, str)
        or not source
        or not isinstance(mirror, str)
        or not mirror
        or direct_route_identity(
            attempt.provider_identity, attempt.provider_candidate_id, source, mirror
        )
        != artifact.artifact_identity
    ):
        raise _blocked()


async def review_direct(
    db: AsyncSession, row: DownloadHistory, action: TransferAction, *, lock: bool
) -> DirectTransfer:
    match = re.fullmatch(r"direct:([1-9][0-9]{0,17})", row.external_id or "")
    if (
        not match
        or row.download_client_config_id is not None
        or row.indexer_id is not None
        or row.download_url != f"pullbox-direct://attempt/{match[1]}"
    ):
        raise _blocked()
    attempt = await db.get(
        DirectAcquisitionAttempt, int(match[1]), populate_existing=True, with_for_update=lock
    )
    if (
        not attempt
        or attempt.issue_id != row.issue_id
        or attempt.replace_existing_file
        or attempt.library_file_id is not None
        or attempt.cancelled_at
        or len(attempt.artifact_attempts) != 1
        or row.title
        != (attempt.candidate_snapshot.get("display_title") or attempt.provider_candidate_id)
        or await db.scalar(
            select(DownloadHistory.id)
            .where(
                DownloadHistory.id != row.id,
                DownloadHistory.download_client == DownloadClientType.DIRECT,
                or_(
                    DownloadHistory.external_id == row.external_id,
                    DownloadHistory.download_url == row.download_url,
                ),
            )
            .limit(1)
        )
    ):
        raise _blocked()
    artifact = attempt.artifact_attempts[0]
    if lock:
        await db.refresh(artifact, with_for_update=True)
    if (
        not artifact.is_selected
        or artifact.acquisition_attempt_id != attempt.id
        or artifact.route_kind != DirectArtifactRouteKind.DIRECT
        or row.file_size != artifact.expected_size
        or row.state.value != attempt.state.value
        or artifact.state.value != attempt.state.value
        or row.next_retry_at != attempt.next_retry_at
        or artifact.next_retry_at != row.next_retry_at
    ):
        raise _blocked()
    effect: TransferEffect
    provider_evidence = None
    if action == "retry":
        _verify_route(attempt, artifact)
        if (
            row.state != DownloadState.FAILED
            or row.cancelled
            or row.next_retry_at
            or not attempt.provider_config_id
            or attempt.requested_coverage.get("issue_numbers")
            != [row.issue.effective_issue_number_text]
            or artifact.quarantine_path is not None
            or artifact.bytes_transferred
            or artifact.etag
            or artifact.last_modified_at
            or attempt.failure_class
            not in (
                DirectArtifactFailureClass.TRANSIENT_SOURCE,
                DirectArtifactFailureClass.TRANSIENT_HOST,
                DirectArtifactFailureClass.PROVIDER_UNAVAILABLE,
            )
            or artifact.failure_class != attempt.failure_class
            or await BlocklistService.get_blocked_direct_artifact_routes(
                db, {artifact.artifact_identity}
            )
            or not await asyncio.to_thread(_empty_workspace, attempt.id, artifact.id)
        ):
            raise _blocked()
        provider = await db.get(
            DirectProviderConfig,
            attempt.provider_config_id,
            populate_existing=True,
            with_for_update=lock,
        )
        if (
            not provider
            or not provider.enabled
            or provider.provider_id != attempt.provider_identity
            or provider.state not in (DirectProviderState.HEALTHY, DirectProviderState.DEGRADED)
        ):
            raise _blocked()
        provider_evidence = (provider.endpoint, provider.state, provider.updated_at)
        effect = "retry_once"
    elif row.completed_at or attempt.completed_at or artifact.completed_at:
        raise _blocked()
    elif row.state == DownloadState.PAUSED and row.next_retry_at is None:
        effect = "stop_paused_direct"
    elif (
        row.state == DownloadState.RETRY_PENDING
        and row.next_retry_at
        and row.next_retry_at > datetime.now(UTC)
    ):
        effect = "stop_scheduled_retry"
    else:
        raise _blocked()
    evidence = (
        direct_evidence(attempt),
        attempt.plan_snapshot,
        attempt.progress_revision,
        attempt.request_key,
        attempt.failure_class,
        attempt.failure_code,
        attempt.completed_at,
        artifact.id,
        artifact.artifact_identity,
        artifact.host_kind,
        artifact.updated_at,
        artifact.bytes_transferred,
        artifact.quarantine_path,
        artifact.failure_class,
        artifact.failure_code,
        provider_evidence,
    )
    return DirectTransfer(attempt, artifact, effect, evidence)


async def apply_direct(db: AsyncSession, transfer: DirectTransfer, row: DownloadHistory) -> None:
    attempt, artifact = transfer.attempt, transfer.artifact
    now = datetime.now(UTC)
    if transfer.effect == "retry_once":
        reopen_terminal_acquisition_for_retry(attempt, artifact)
        attempt.max_retries = artifact.max_retries = 0
        transition_acquisition(attempt, DirectAcquisitionState.QUEUED, at=now)
        record_acquisition_plan(
            attempt,
            revision=attempt.plan_revision + 1,
            snapshot=dict(attempt.plan_snapshot, reviewed_retry_once=True),
        )
        attempt.error_message = artifact.error_message = None
        row.completed_at = None
    else:
        # Do not invoke executor.cancel: it removes the partial file and its checkpoint.
        attempt.next_retry_at = artifact.next_retry_at = None
        attempt.failure_class = artifact.failure_class = DirectArtifactFailureClass.USER_ACTION
        attempt.failure_code = artifact.failure_code = "user_cancelled"
        attempt.error_message = artifact.error_message = "Cancelled by user"
        transition_artifact(artifact, DirectArtifactState.CANCELLED, at=now)
        transition_acquisition(attempt, DirectAcquisitionState.CANCELLED, at=now)
        advance_acquisition_progress(
            attempt,
            revision=attempt.progress_revision + 1,
            snapshot={
                "schema_version": 1,
                "stage": "cancelled",
                "artifact_attempt_id": artifact.id,
            },
        )
    projected = await sync_direct_download_history(
        db, attempt, artifact, at=now, update_issue_status=transfer.effect == "retry_once"
    )
    if projected.id != row.id:
        raise _blocked()
