"""Intervention queue service — manages pending matches for user review.

When a search finds a release with medium or low confidence, it is
stored as a PendingMatch for the user to approve or reject via the
intervention queue UI. This service handles all CRUD and lifecycle
operations for pending matches.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

import structlog
from sqlalchemy import func, select, update
from sqlalchemy.orm import selectinload

from pullbox.models.direct_acquisition import (
    DirectAcquisitionAttempt,
    DirectAcquisitionState,
    DirectArtifactAttempt,
    DirectArtifactFailureClass,
    DirectArtifactState,
)
from pullbox.models.download import DownloadState
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.services.direct_acquisition_planner_service import (
    DirectAcquisitionPlanningError,
    DirectAcquisitionPlanningResult,
    plan_direct_acquisition,
)
from pullbox.services.direct_acquisition_state import (
    advance_acquisition_progress,
    transition_acquisition,
    transition_artifact,
)
from pullbox.services.direct_artifact_pack import RECOVERABLE_PACK_FAILURES
from pullbox.services.direct_artifact_quarantine import (
    DirectArtifactValidationError,
    validate_direct_resource_approval,
)
from pullbox.services.direct_pack_review import requires_retained_pack
from pullbox.services.download_service import ReviewSubmissionFailure
from pullbox.services.intervention_policy import (
    InterventionConflictError,
    InterventionSubmissionError,
    check_approval,
)
from pullbox.services.intervention_retention import DEFAULT_REVIEW_DAYS
from pullbox.services.issue_acquisition import (
    intervention_lane_clause,
    is_intervention_recovery,
    no_submission_hold,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.download import DownloadHistory
    from pullbox.providers.artifact_hosts.contract import HostResolutionRequest
    from pullbox.providers.base import ReleaseResult
    from pullbox.services.airdcpp_search_types import DcValidatedCandidate
    from pullbox.services.direct_one_shot_review import OneShotFile, OneShotReview, SeriesLinkOffer
    from pullbox.services.direct_search_coordinator import DirectValidatedCandidate
    from pullbox.services.download_service import DownloadService
    from pullbox.services.intervention_comparison import Comparison
    from pullbox.services.release_validator import ValidationResult

logger = structlog.get_logger(__name__)


async def _pending_for_decision(
    session: AsyncSession, pending_id: int, *, bulk: bool
) -> PendingMatch:
    pm = await session.get(PendingMatch, pending_id, populate_existing=True)
    if pm is None:
        if bulk:
            raise InterventionConflictError(
                "This review is no longer available. Refresh the queue."
            )
        raise ValueError(f"Pending match {pending_id} not found")
    if pm.status != PendingMatchStatus.PENDING:
        if bulk:
            raise InterventionConflictError("Already resolved. Check Intervention History.")
        raise ValueError(f"Pending match {pending_id} is not pending (status={pm.status})")
    if bulk and (
        pm.match_details.get("failure_class") is not None
        or is_intervention_recovery(pm.match_details)
    ):
        raise InterventionConflictError("Open Recovery to handle this item individually.")
    if pm.match_details.get("submission_hold") is not None:
        raise InterventionConflictError(
            "Check the held transfer in Downloads before deciding this match."
        )
    return pm


async def _retire_review_locator(session: AsyncSession, previous: PendingMatch) -> bool:
    """Free the unique issue/URL pair, retaining the historical decision and evidence."""
    from pullbox.services.blocklist_service import BlocklistService

    if is_direct_pending_match(previous):
        return False  # The direct attempt locator is also its recovery identity.
    if previous.status == PendingMatchStatus.REJECTED:
        if previous.match_details.get("resolution_reason") != "release_blocklisted":
            return False
    elif previous.status != PendingMatchStatus.EXPIRED:
        return False
    if await BlocklistService.is_release_blocked(session, previous.release_title):
        return False
    retired = await session.scalar(
        update(PendingMatch)
        .where(
            PendingMatch.id == previous.id,
            PendingMatch.status == previous.status,
            PendingMatch.download_url == previous.download_url,
        )
        .values(download_url=f"pullbox-history://{previous.status}/{previous.id}")
        .returning(PendingMatch.id)
    )
    return retired is not None


class DirectRunnerLike(Protocol):
    async def dispatch(
        self,
        acquisition_id: int,
        artifact_id: int,
        *,
        initial_source: HostResolutionRequest | None = None,
    ) -> bool: ...


DirectPlanner = Callable[..., Awaitable[DirectAcquisitionPlanningResult]]
DirectRunnerGetter = Callable[[], DirectRunnerLike]


def _direct_candidate_match_details(snapshot: dict[str, object]) -> dict[str, object]:
    """Extract redacted parsed evidence from a durable direct candidate snapshot."""
    parsed = snapshot.get("parsed")
    if not isinstance(parsed, dict):
        return {}

    details: dict[str, object] = {}
    series_title = parsed.get("series_title")
    if isinstance(series_title, str) and series_title.strip():
        details["parsed_series"] = series_title.strip()

    issue_numbers = parsed.get("issue_numbers")
    if isinstance(issue_numbers, list) and issue_numbers:
        issue_number = issue_numbers[0]
        if isinstance(issue_number, str | int | float) and not isinstance(issue_number, bool):
            details["parsed_issue"] = issue_number

    year = parsed.get("year")
    if isinstance(year, int) and not isinstance(year, bool):
        details["parsed_year"] = year
    return details


async def _direct_artifact_host_kind(
    session: AsyncSession,
    attempt_id: int,
) -> str | None:
    """Return the selected artifact host, falling back to the latest attempted route."""
    result = await session.execute(
        select(DirectArtifactAttempt.host_kind)
        .where(DirectArtifactAttempt.acquisition_attempt_id == attempt_id)
        .order_by(
            DirectArtifactAttempt.is_selected.desc(),
            DirectArtifactAttempt.sequence_no.desc(),
        )
        .limit(1)
    )
    host_kind = result.scalar_one_or_none()
    return host_kind.value if host_kind is not None else None


class InterventionService:
    """Manages the intervention queue for ambiguous search matches."""

    def __init__(
        self,
        download_service: DownloadService | None = None,
        *,
        direct_planner: DirectPlanner = plan_direct_acquisition,
        direct_runner_getter: DirectRunnerGetter | None = None,
    ) -> None:
        self._download_service = download_service
        self._direct_planner = direct_planner
        self._direct_runner_getter = direct_runner_getter

    async def create_pending_match(
        self,
        session: AsyncSession,
        issue_id: int,
        release: ReleaseResult,
        validation: ValidationResult,
        indexer_id: int | None = None,
        *,
        review_notes: tuple[str, ...] = (),
        comparison: Comparison | None = None,
    ) -> PendingMatch | None:
        """Create a pending match if one doesn't already exist for this issue+URL.

        Returns None if a duplicate already exists.
        """
        # Check for existing pending match with same issue+URL
        existing = await session.execute(
            select(PendingMatch).where(
                PendingMatch.issue_id == issue_id,
                PendingMatch.download_url == release.download_url,
            )
        )
        previous = existing.scalar_one_or_none()
        if previous is not None and not await _retire_review_locator(session, previous):
            logger.debug(
                "pending_match_duplicate_skipped",
                issue_id=issue_id,
                pending_id=previous.id,
            )
            return None

        match_details: dict[str, object] = {
            "parsed_series": getattr(validation.parsed, "series_name", None),
            "parsed_issue": getattr(validation.parsed, "issue_number", None),
            "parsed_year": getattr(validation.parsed, "year", None),
            "parsed_type": getattr(getattr(validation.parsed, "issue_type", None), "value", None),
            "series_similarity": validation.series_similarity,
            "series_match_type": ("exact" if validation.series_similarity >= 0.95 else "fuzzy"),
            "issue_match": validation.issue_match,
            "year_match": validation.year_match,
            "type_match": validation.issue_type_match,
            "review_reason": validation.review_reason,
            "review_notes": list(review_notes),
            "comparison": comparison,
            "rejection_flags": [],
            "size_warning": validation.size_warning,
            "indexer_name": release.indexer_name,
            "age_days": release.age_days,
            "seeders": release.seeders,
            "leechers": release.leechers,
            "info_url": release.info_url,
        }

        pm = PendingMatch(
            issue_id=issue_id,
            release_title=release.title,
            download_url=release.download_url,
            indexer_id=indexer_id if indexer_id is not None else release.indexer_id,
            is_torrent=release.is_torrent,
            file_size=release.size_bytes,
            confidence=validation.confidence.value,
            match_details=match_details,
        )
        session.add(pm)
        await session.flush()

        logger.info(
            "pending_match_created",
            pending_id=pm.id,
            issue_id=issue_id,
            confidence=validation.confidence.value,
            release_title=release.title,
        )
        return pm

    async def create_dc_pending_match(
        self,
        session: AsyncSession,
        issue_id: int,
        result: DcValidatedCandidate,
        search_log_id: int,
        *,
        review_notes: tuple[str, ...] = (),
        comparison: Comparison | None = None,
    ) -> PendingMatch | None:
        """Use the shared review UI while preserving the exact client/file route."""
        from pullbox.services.airdcpp_search_acquisition import dc_review_snapshot

        pending = await self.create_pending_match(
            session,
            issue_id,
            result.release,
            result.validation,
            review_notes=review_notes,
            comparison=comparison,
        )
        if pending is not None:
            pending.match_details = {
                **pending.match_details,
                "source_kind": "dc",
                "dc_route_snapshot": dc_review_snapshot(
                    result, issue_id=issue_id, search_log_id=search_log_id
                ),
            }
            await session.flush()
        return pending

    async def create_direct_pending_match(
        self,
        session: AsyncSession,
        issue_id: int,
        attempt_id: int,
        result: DirectValidatedCandidate,
        *,
        review_notes: tuple[str, ...] = (),
        comparison: Comparison | None = None,
    ) -> PendingMatch | None:
        """Adapt one direct candidate into the existing intervention contract."""
        locator = f"pullbox-direct://attempt/{attempt_id}"
        existing = await session.execute(
            select(PendingMatch).where(
                PendingMatch.issue_id == issue_id,
                PendingMatch.download_url == locator,
            )
        )
        if existing.scalar_one_or_none() is not None:
            logger.debug(
                "direct_pending_match_duplicate_skipped",
                issue_id=issue_id,
                attempt_id=attempt_id,
            )
            return None

        validation = result.validation
        parsed = result.candidate.parsed
        pending_match = PendingMatch(
            issue_id=issue_id,
            release_title=result.candidate.display_title,
            download_url=locator,
            indexer_id=None,
            is_torrent=False,
            file_size=None,
            confidence=validation.confidence.value,
            match_details={
                "source_kind": "direct",
                "direct_attempt_id": attempt_id,
                "provider_identity": result.provider.provider_identity,
                "provider_name": result.provider.display_name,
                "parsed_series": parsed.series_title,
                "parsed_issue": parsed.issue_numbers[0] if parsed.issue_numbers else None,
                "parsed_year": parsed.year,
                "parsed_type": parsed.edition,
                "format": parsed.format,
                "quality": parsed.quality,
                "provider_confidence": result.candidate.provider_confidence,
                "series_similarity": validation.series_similarity,
                "series_match_type": ("exact" if validation.series_similarity >= 0.95 else "fuzzy"),
                "issue_match": validation.issue_match,
                "year_match": validation.year_match,
                "type_match": validation.issue_type_match,
                "review_reason": validation.review_reason,
                "review_notes": list(review_notes),
                "comparison": comparison,
                "rejection_flags": [],
                "size_warning": validation.size_warning,
            },
        )
        session.add(pending_match)
        await session.flush()
        logger.info(
            "direct_pending_match_created",
            pending_id=pending_match.id,
            issue_id=issue_id,
            attempt_id=attempt_id,
            confidence=validation.confidence.value,
        )
        return pending_match

    async def create_direct_attempt_intervention(
        self,
        session: AsyncSession,
        attempt: DirectAcquisitionAttempt,
        *,
        compared_fields: dict[str, dict[str, str]] | None = None,
    ) -> PendingMatch:
        """Create or reopen an intervention row for a failed direct attempt."""
        locator = f"pullbox-direct://attempt/{attempt.id}"
        pending_match = (
            await session.execute(
                select(PendingMatch).where(
                    PendingMatch.issue_id == attempt.issue_id,
                    PendingMatch.download_url == locator,
                )
            )
        ).scalar_one_or_none()
        snapshot = attempt.candidate_snapshot or {}
        semantic = snapshot.get("semantic_decision")
        semantic_details = semantic if isinstance(semantic, dict) else {}
        details = dict(pending_match.match_details or {}) if pending_match is not None else {}
        # A retry may fail at a different stage. Retain search evidence, not
        # the previous resolution, action prompts or artifact-specific checks.
        for key in (
            "resolution_reason",
            "recovery_attempt_id",
            "rejection_reason",
            "metadata_failure_code",
            "safety_block",
            "artifact_host_kind",
            "pack_compared_fields",
            "pack_review_reason",
            "review_reason",
        ):
            details.pop(key, None)
        details.update(_direct_candidate_match_details(snapshot))
        artifact_host_kind = await _direct_artifact_host_kind(session, attempt.id)
        details.update(
            {
                "source_kind": "direct",
                "direct_attempt_id": attempt.id,
                "provider_identity": attempt.provider_identity,
                "provider_name": attempt.provider_identity,
                "series_similarity": semantic_details.get("series_similarity"),
                "series_match_type": semantic_details.get("match_type") or "exact",
                "failure_class": (
                    attempt.failure_class.value if attempt.failure_class is not None else None
                ),
                "failure_code": attempt.failure_code,
            }
        )
        if artifact_host_kind is not None:
            details["artifact_host_kind"] = artifact_host_kind
        if (attempt.plan_snapshot or {}).get("metadata_failure_code") == "partial_issue":
            details["metadata_failure_code"] = "partial_issue"
        safety_review = (attempt.plan_snapshot or {}).get("safety_review")
        if isinstance(safety_review, dict):
            details["safety_block"] = dict(safety_review)
        if attempt.failure_code == "direct_pack_member_metadata" and compared_fields:
            details["pack_compared_fields"] = compared_fields
        if attempt.failure_code in RECOVERABLE_PACK_FAILURES:
            details["pack_review_reason"] = attempt.error_message
        if attempt.failure_code == "direct_file_identity":
            details["review_reason"] = attempt.error_message
        if pending_match is None:
            pending_match = PendingMatch(
                issue_id=attempt.issue_id,
                release_title=str(snapshot.get("display_title") or attempt.provider_candidate_id),
                download_url=locator,
                indexer_id=None,
                is_torrent=False,
                file_size=None,
                confidence=str(semantic_details.get("confidence") or "low"),
                match_details=details,
            )
            session.add(pending_match)
        else:
            pending_match.status = PendingMatchStatus.PENDING
            pending_match.resolved_at = None
            pending_match.resolved_by = None
            pending_match.match_details = details
        await session.flush()
        logger.info(
            "direct_attempt_intervention_created",
            pending_id=pending_match.id,
            issue_id=attempt.issue_id,
            attempt_id=attempt.id,
            failure_code=attempt.failure_code,
        )
        return pending_match

    async def approve_match(
        self,
        session: AsyncSession,
        pending_id: int,
        *,
        bulk: bool = False,
    ) -> DownloadHistory | DirectAcquisitionAttempt:
        """Approve a pending match and send it to the download client.

        Raises:
            ValueError: If pending match not found or not in PENDING status.
        """
        pm = await _pending_for_decision(session, pending_id, bulk=bulk)

        if pm.match_details.get("source_kind") == "client_file":
            raise ValueError("Retry post-processing on the existing download instead.")
        if pm.match_details.get("source_kind") == "dc":
            if pm.match_details.get("failure_class"):
                raise ValueError(
                    "Use the AirDC++ recovery actions to recheck, retry, or cancel this request."
                )
            from pullbox.services.airdcpp_search_acquisition import (
                acquire_dc_candidate,
                dc_review_candidate,
            )

            candidate, search_log_id = dc_review_candidate(pm)
            await check_approval(session, pm)
            download, created = await acquire_dc_candidate(
                session,
                candidate=candidate,
                issue_id=pm.issue_id,
                search_log_id=search_log_id,
                request_key=f"dc-review:{pm.id}",
                automatic=False,
            )
            if not created:
                raise InterventionConflictError(
                    "This issue already has a download. Check Downloads."
                )
            if download.state == DownloadState.FAILED:
                await session.commit()
                raise InterventionSubmissionError(ReviewSubmissionFailure.FAILED)
            pm.status = PendingMatchStatus.APPROVED
            pm.resolved_at = datetime.now(UTC)
            pm.resolved_by = "user"
            return download

        direct_attempt_id = _direct_attempt_id(pm)
        if direct_attempt_id is not None:
            return await self._approve_direct_match(session, pm, direct_attempt_id)

        if self._download_service is None:
            if bulk:
                raise InterventionConflictError("No download client is configured. Check Settings.")
            raise RuntimeError("No download service configured")

        await check_approval(session, pm, serialize=True)

        # Reconstruct ReleaseResult from stored data
        from pullbox.providers.base import ReleaseResult

        release = ReleaseResult(
            title=pm.release_title,
            indexer_name=pm.match_details.get("indexer_name", "unknown"),
            download_url=pm.download_url,
            size_bytes=pm.file_size,
            age_days=pm.match_details.get("age_days"),
            seeders=pm.match_details.get("seeders"),
            leechers=pm.match_details.get("leechers"),
            grabs=None,
            is_torrent=pm.is_torrent,
            category=None,
            published_at=None,
            indexer_id=pm.indexer_id,
        )

        from pullbox.services.submission_guard import SubmissionHeldError

        try:
            download = await self._download_service.send_to_client(
                session, release, pm.issue_id, pm.indexer_id, review=pm
            )
        except SubmissionHeldError as exc:
            raise InterventionConflictError(str(exc)) from exc
        if download.state in (DownloadState.FAILED, DownloadState.QUEUED):
            reason = ReviewSubmissionFailure.FAILED
            if download.error_message in tuple(ReviewSubmissionFailure):
                reason = ReviewSubmissionFailure(download.error_message)
            # Both HTTP error handling and bulk rollback must retain this attempt.
            await session.commit()
            raise InterventionSubmissionError(reason)

        pm.status = PendingMatchStatus.APPROVED
        pm.resolved_at = datetime.now(UTC)
        pm.resolved_by = "user"

        logger.info(
            "pending_match_approved",
            pending_id=pending_id,
            issue_id=pm.issue_id,
            release_title=pm.release_title,
        )
        return download

    async def one_shot_offer(
        self,
        session: AsyncSession,
        pm: PendingMatch,
        file: OneShotFile | None,
        *,
        resume_token: str | None = None,
    ) -> OneShotReview | SeriesLinkOffer | None:
        from pullbox.models.issue import Issue
        from pullbox.services.direct_one_shot_review import assess_one_shot, returned_file

        if (file is None and not resume_token) or pm.status != PendingMatchStatus.PENDING:
            return None
        attempt_id = _direct_attempt_id(pm)
        if not attempt_id:
            return None
        attempt = await session.scalar(
            select(DirectAcquisitionAttempt).where(
                DirectAcquisitionAttempt.id == attempt_id,
                DirectAcquisitionAttempt.issue_id == pm.issue_id,
                DirectAcquisitionAttempt.state == DirectAcquisitionState.INTERVENTION,
                DirectAcquisitionAttempt.failure_code == "artifact_coverage_unverified",
                ~DirectAcquisitionAttempt.artifact_attempts.any(),
            )
        )
        if not attempt:
            return None
        if resume_token is not None:
            series_id = await session.scalar(select(Issue.series_id).where(Issue.id == pm.issue_id))
            file = returned_file(resume_token, attempt, pm.id, series_id) if series_id else None
        if not file:
            return None
        return await assess_one_shot(session, attempt, pm.id, file, offer_link=resume_token is None)

    async def confirm_one_shot(
        self, session: AsyncSession, pm: PendingMatch, token: str
    ) -> DirectAcquisitionAttempt:
        attempt_id = _direct_attempt_id(pm)
        if not attempt_id or pm.status != PendingMatchStatus.PENDING or not token:
            raise DirectAcquisitionPlanningError(
                "one_shot_review_changed", "Review the current result again."
            )
        return await self._approve_direct_match(session, pm, attempt_id, one_shot_token=token)

    async def _approve_direct_match(
        self,
        session: AsyncSession,
        pending_match: PendingMatch,
        attempt_id: int,
        *,
        one_shot_token: str | None = None,
    ) -> DirectAcquisitionAttempt:
        attempt = (
            await session.execute(
                select(DirectAcquisitionAttempt)
                .options(selectinload(DirectAcquisitionAttempt.artifact_attempts))
                .where(DirectAcquisitionAttempt.id == attempt_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if attempt is None or attempt.issue_id != pending_match.issue_id:
            raise ValueError("Pending match has an invalid direct attempt reference")
        if attempt.state not in {
            DirectAcquisitionState.INTERVENTION,
            DirectAcquisitionState.DISCOVERED,
            DirectAcquisitionState.PLANNED,
        }:
            raise InterventionConflictError(
                "This download is no longer awaiting approval. Check Downloads."
            )
        # A failed route alone does not mean the file was already retrieved.
        retained = requires_retained_pack(attempt) or any(
            item.is_selected and item.quarantine_path for item in attempt.artifact_attempts
        )
        if not retained:
            await check_approval(session, pending_match, attempt=attempt)
        if one_shot_token is not None and (
            attempt.state != DirectAcquisitionState.INTERVENTION
            or attempt.artifact_attempts
            or attempt.failure_code != "artifact_coverage_unverified"
        ):
            raise DirectAcquisitionPlanningError(
                "one_shot_review_changed", "Review the current result again."
            )

        from pullbox.services.direct_pack_completion import (
            is_pack_ownership_failure,
            reconcile_fulfilled_pack,
        )

        if is_pack_ownership_failure(attempt):
            from pullbox.models.issue import Issue, IssueStatus

            pending_issue_id = pending_match.issue_id
            if await reconcile_fulfilled_pack(session, attempt_id):
                await session.commit()
                return attempt
            # Do not requeue an already-owned issue when its current file could
            # not be verified. Keep the actionable recovery and retained pack.
            await session.refresh(pending_match)
            await session.refresh(attempt, attribute_names=["artifact_attempts"])
            issue = await session.get(Issue, pending_issue_id, populate_existing=True)
            if issue is not None and issue.status is IssueStatus.OWNED:
                raise DirectArtifactValidationError(
                    code="direct_pack_completion_unverified",
                    message=(
                        "The library copy needs review before this pack can be reconciled. "
                        "Check the issue's registered file and metadata. "
                        "No new download was started; the retained pack is unchanged."
                    ),
                )

        initial_source = None
        if requires_retained_pack(attempt) or attempt.failure_code == "direct_file_identity":
            selected = [item for item in attempt.artifact_attempts if item.is_selected]
            if (
                len(selected) != 1
                or not selected[0].quarantine_path
                or not await asyncio.to_thread(Path(selected[0].quarantine_path).is_file)
            ):
                kind = "comic" if attempt.failure_code == "direct_file_identity" else "pack"
                raise DirectArtifactValidationError(
                    code="artifact_quarantine_missing",
                    message=(
                        f"The retained {kind} is missing. Restore it or manually import the "
                        "correct issue file. No new download was started."
                    ),
                )
        elif (
            attempt.failure_code == "direct_metadata_review_required"
            and not is_pack_ownership_failure(attempt)
        ):
            raise DirectArtifactValidationError(
                code="direct_metadata_review_required",
                message=(
                    "This file needs individual metadata review. Refresh Recovery and "
                    "choose Review metadata. No new download was queued."
                ),
            )
        if not attempt.artifact_attempts:
            if attempt.failure_class is DirectArtifactFailureClass.SAFETY:
                raise ValueError("Safety recovery requires a retained artifact, not a new download")
            # Keep earlier bulk decisions independent of this provider call and its plan.
            await session.commit()
            try:
                if one_shot_token is None:
                    planned = await self._direct_planner(session, acquisition_id=attempt_id)
                else:
                    planned = await self._direct_planner(
                        session,
                        acquisition_id=attempt_id,
                        one_shot=(pending_match.id, one_shot_token),
                    )
            except DirectAcquisitionPlanningError as exc:
                if exc.code == "candidate_not_found":
                    pending_match.status = PendingMatchStatus.EXPIRED
                    pending_match.resolved_at = datetime.now(UTC)
                    pending_match.resolved_by = "system"
                    details = dict(pending_match.match_details or {})
                    details["resolution_reason"] = exc.code
                    pending_match.match_details = details
                    await session.commit()
                raise
            attempt = planned.attempt
            artifact = planned.selected_artifact
            initial_source = planned.initial_source
            # A competing download may have arrived during provider resolution.
            # Do not leave a runnable plan for restart recovery if approval is stale.
            try:
                await check_approval(session, pending_match, attempt=attempt, serialize=True)
            except Exception:
                await session.rollback()
                raise
        else:
            selected = [artifact for artifact in attempt.artifact_attempts if artifact.is_selected]
            if len(selected) != 1:
                raise ValueError("Direct attempt does not have one selected artifact to resume")
            artifact = selected[0]

        safety_review = (attempt.plan_snapshot or {}).get("safety_review")
        is_safety_intervention = (
            DirectAcquisitionState(attempt.state) is DirectAcquisitionState.INTERVENTION
            and attempt.failure_class is DirectArtifactFailureClass.SAFETY
        )
        can_override_safety_once = (
            is_safety_intervention
            and attempt.failure_code == "artifact_resource_safety_review"
            and isinstance(safety_review, dict)
            and safety_review.get("overrideable") is True
            and artifact.quarantine_path
        )
        if can_override_safety_once:
            assert isinstance(safety_review, dict)
            assert artifact.quarantine_path is not None
            await asyncio.to_thread(
                validate_direct_resource_approval, Path(artifact.quarantine_path), safety_review
            )
            transition_acquisition(attempt, DirectAcquisitionState.POST_PROCESSING)
            transition_artifact(artifact, DirectArtifactState.VALIDATING)
            plan_snapshot = dict(attempt.plan_snapshot or {})
            approved_review = dict(safety_review)
            approved_review["allowed_once"] = True
            plan_snapshot["safety_review"] = approved_review
            attempt.plan_snapshot = plan_snapshot
            details = dict(pending_match.match_details or {})
            details["safety_override_allowed_once"] = True
            pending_match.match_details = details
        elif is_safety_intervention:
            raise ValueError("This direct artifact safety failure cannot be overridden")

        # Persist the planned attempt before the runner opens its own session,
        # but keep the user review pending until dispatch has accepted it.
        await session.commit()

        runner_getter = self._direct_runner_getter or _get_direct_runner
        runner = runner_getter()
        dispatched = await runner.dispatch(
            attempt.id,
            artifact.id,
            initial_source=initial_source,
        )
        if not dispatched:
            raise RuntimeError("Direct acquisition dispatch was not accepted")
        pending_match.status = PendingMatchStatus.APPROVED
        pending_match.resolved_at = datetime.now(UTC)
        pending_match.resolved_by = "user"
        await session.commit()
        logger.info(
            "direct_pending_match_approved",
            pending_id=pending_match.id,
            issue_id=pending_match.issue_id,
            attempt_id=attempt.id,
        )
        return attempt

    async def retry_direct_recovery(
        self,
        session: AsyncSession,
        pending_id: int,
    ) -> DirectAcquisitionAttempt:
        """Resolve a failed direct candidate again without replaying its stale artifact."""
        pending_match = await session.get(PendingMatch, pending_id)
        if pending_match is None or pending_match.status != PendingMatchStatus.PENDING:
            raise ValueError("Direct recovery item is not pending")
        attempt_id = _direct_attempt_id(pending_match)
        if attempt_id is None or not (pending_match.match_details or {}).get("failure_class"):
            raise ValueError("Pending match is not a direct acquisition recovery")

        prior = await session.get(DirectAcquisitionAttempt, attempt_id)
        if prior is None or prior.issue_id != pending_match.issue_id:
            raise ValueError("Pending match has an invalid direct attempt reference")
        if prior.failure_code == "direct_file_identity":
            raise ValueError("Use Retry import to recheck the retained comic, not a new download.")
        if prior.failure_code == "direct_metadata_review_required":
            raise ValueError(
                "Review the retained file metadata instead of refreshing download routes."
            )
        if prior.failure_code in RECOVERABLE_PACK_FAILURES:
            raise ValueError(
                "Use Retry import to recheck the retained pack, not refresh download routes."
            )
        if prior.failure_class is DirectArtifactFailureClass.SAFETY:
            raise ValueError(
                "Review the retained file for size approval or other safety findings "
                "instead of refreshing download routes."
            )

        fresh = DirectAcquisitionAttempt(
            request_key=f"direct-recovery:{uuid4().hex}",
            issue_id=prior.issue_id,
            search_log_id=prior.search_log_id,
            provider_config_id=prior.provider_config_id,
            provider_identity=prior.provider_identity,
            provider_candidate_id=prior.provider_candidate_id,
            state=DirectAcquisitionState.DISCOVERED,
            requested_coverage=dict(prior.requested_coverage or {}),
            candidate_snapshot=dict(prior.candidate_snapshot or {}),
            progress_snapshot={"schema_version": 1, "stage": "discovered", "recovery_of": prior.id},
            max_retries=prior.max_retries,
            replace_existing_file=prior.replace_existing_file,
        )
        session.add(fresh)
        await session.flush()
        try:
            planned = await self._direct_planner(session, acquisition_id=fresh.id)
        except Exception:
            await session.delete(fresh)
            await session.flush()
            raise

        # Persist the fresh plan before dispatch while retaining the recovery
        # row when the runner rejects or cannot start the attempt.
        await session.commit()

        runner_getter = self._direct_runner_getter or _get_direct_runner
        dispatched = await runner_getter().dispatch(
            planned.attempt.id,
            planned.selected_artifact.id,
            initial_source=planned.initial_source,
        )
        if not dispatched:
            raise RuntimeError("Direct acquisition dispatch was not accepted")
        details = dict(pending_match.match_details or {})
        details["resolution_reason"] = "recovery_replanned"
        details["recovery_attempt_id"] = fresh.id
        pending_match.match_details = details
        pending_match.status = PendingMatchStatus.APPROVED
        pending_match.resolved_at = datetime.now(UTC)
        pending_match.resolved_by = "user"
        from pullbox.services.intervention_decisions import preserve_closed_attempts

        await session.flush()
        await preserve_closed_attempts(session, pending_id)
        await session.commit()
        logger.info(
            "direct_acquisition_recovery_replanned",
            pending_id=pending_id,
            issue_id=pending_match.issue_id,
            prior_attempt_id=prior.id,
            fresh_attempt_id=fresh.id,
        )
        return planned.attempt

    async def reject_match(
        self,
        session: AsyncSession,
        pending_id: int,
        reason: str | None = None,
        *,
        blocklist: bool = False,
        bulk: bool = False,
    ) -> bool:
        """Reject for this issue only, or explicitly blocklist the release globally.

        Returns whether the rejected release is now covered by the blocklist.

        Raises:
            ValueError: If pending match not found or not in PENDING status.
        """
        pm = await _pending_for_decision(session, pending_id, bulk=bulk)

        from pullbox.core.partial_issue import needs_complete_copy

        recovery = is_intervention_recovery(pm.match_details)
        incomplete = needs_complete_copy(pm.match_details, pm.release_title)
        if blocklist and (recovery or incomplete):
            raise InterventionConflictError("Recovery items cannot be blocklisted here.")
        if recovery and pm.match_details.get("source_kind") == "client_file":
            from pullbox.services.post_processing_recovery import dismiss_recovery

            download_id = pm.match_details.get("download_id")
            if type(download_id) is not int:
                raise InterventionConflictError("Check this download in Post-processing History.")
            try:
                await dismiss_recovery(session, download_id, pending_id=pending_id)
            except ValueError as exc:
                raise InterventionConflictError(str(exc)) from exc
            return False
        if incomplete:
            from pullbox.services.direct_metadata_recovery import dismiss_incomplete_recovery

            await dismiss_incomplete_recovery(session, pending_id)
            return False

        if pm.match_details.get("source_kind") == "dc" and pm.match_details.get("failure_class"):
            raise ValueError("Use Cancel request to safely stop this AirDC++ request.")
        direct_attempt_id = _direct_attempt_id(pm)
        dismiss = recovery
        if direct_attempt_id is not None:
            attempt = await session.get(
                DirectAcquisitionAttempt, direct_attempt_id, populate_existing=True
            )
            if attempt is None or attempt.issue_id != pm.issue_id:
                raise ValueError("Pending match has an invalid direct attempt reference")
            attempt_state = DirectAcquisitionState(attempt.state)
            if attempt_state in {
                DirectAcquisitionState.COMPLETED,
                DirectAcquisitionState.CANCELLED,
                DirectAcquisitionState.FAILED,
            }:
                if bulk:
                    raise InterventionConflictError(
                        "This download has ended. Review the result individually."
                    )
                if blocklist:
                    raise InterventionConflictError(
                        "This download has ended. Dismiss the review instead."
                    )
                dismiss = True
            elif attempt_state not in {
                DirectAcquisitionState.INTERVENTION,
                DirectAcquisitionState.DISCOVERED,
                DirectAcquisitionState.PLANNED,
            }:
                raise InterventionConflictError("This download is already active. Check Downloads.")
            else:
                # Older packs used the same code before any library copy existed.
                marker = (attempt.plan_snapshot or {}).get("paired_metadata_copy")
                codes = (attempt.failure_code, pm.match_details.get("failure_code"))
                if marker is not None and "direct_metadata_review_required" in codes:
                    from pullbox.services.direct_metadata_recovery import (
                        dismiss_direct_metadata_history,
                    )

                    try:
                        await dismiss_direct_metadata_history(session, pm.id, direct_attempt_id)
                    except ValueError as exc:
                        raise InterventionConflictError(str(exc)) from exc
                transition_acquisition(attempt, DirectAcquisitionState.CANCELLED)
                attempt.failure_class = DirectArtifactFailureClass.USER_ACTION
                attempt.failure_code = "user_rejected"
                attempt.error_message = "The direct result was rejected by the user."
                advance_acquisition_progress(
                    attempt,
                    revision=attempt.progress_revision + 1,
                    snapshot={
                        "schema_version": 1,
                        "stage": "cancelled",
                        "failure_code": "user_rejected",
                    },
                )

        pm.status = PendingMatchStatus.REJECTED
        pm.resolved_at = datetime.now(UTC)
        pm.resolved_by = "user"

        details = dict(pm.match_details or {})
        details["resolution_reason"] = (
            "recovery_dismissed"
            if dismiss
            else "release_blocklisted"
            if blocklist
            else "match_rejected"
        )
        if reason:
            details["rejection_reason"] = reason
        pm.match_details = details

        if details["resolution_reason"] == "match_rejected":
            from pullbox.services.intervention_decisions import reject_title

            await reject_title(session, pm)
        if blocklist:
            from pullbox.core.release_parser import parse_release_title
            from pullbox.models.blocklist import BlocklistReason
            from pullbox.services.blocklist_service import BlocklistService

            parsed = parse_release_title(pm.release_title)
            await BlocklistService.add_entry(
                session,
                pm.release_title,
                BlocklistReason.REJECTED,
                download_url=None
                if pm.match_details.get("source_kind") in ("direct", "dc")
                else pm.download_url,
                issue_id=pm.issue_id,
                indexer_id=pm.indexer_id,
                release_group=parsed.scan_group if parsed else None,
            )
        await session.flush()
        logger.info(
            "pending_match_rejected",
            pending_id=pending_id,
            issue_id=pm.issue_id,
            resolution=details["resolution_reason"],
        )
        return blocklist

    async def get_pending(
        self,
        session: AsyncSession,
        *,
        page: int = 1,
        per_page: int = 20,
        status: PendingMatchStatus | None = PendingMatchStatus.PENDING,
        series_id: int | None = None,
        confidence: str | None = None,
    ) -> tuple[list[PendingMatch], int]:
        """Get paginated pending matches with optional filters.

        Returns (items, total_count).
        """
        from pullbox.models.issue import Issue

        query = select(PendingMatch)
        count_query = select(func.count(PendingMatch.id))

        if status is not None:
            query = query.where(PendingMatch.status == status)
            count_query = count_query.where(PendingMatch.status == status)

        if series_id is not None:
            query = query.join(Issue, PendingMatch.issue_id == Issue.id).where(
                Issue.series_id == series_id
            )
            count_query = count_query.join(Issue, PendingMatch.issue_id == Issue.id).where(
                Issue.series_id == series_id
            )

        if confidence is not None:
            query = query.where(PendingMatch.confidence == confidence)
            count_query = count_query.where(PendingMatch.confidence == confidence)

        total = (await session.execute(count_query)).scalar_one()

        query = query.order_by(PendingMatch.created_at.desc())
        query = query.offset((page - 1) * per_page).limit(per_page)

        result = await session.execute(query)
        items = list(result.scalars().all())

        return items, total

    async def get_pending_count(self, session: AsyncSession) -> int:
        """Count pending matches (PENDING status only)."""
        result = await session.execute(
            select(func.count(PendingMatch.id)).where(
                PendingMatch.status == PendingMatchStatus.PENDING
            )
        )
        return result.scalar_one()

    async def expire_stale(
        self,
        session: AsyncSession,
        max_age_days: int = DEFAULT_REVIEW_DAYS,
    ) -> int:
        """Close ordinary suggestions without releasing any in-flight transfer."""
        if max_age_days <= 0:
            return 0
        now = datetime.now(UTC)
        cutoff = now - timedelta(days=max_age_days)
        expired = await session.scalars(
            update(PendingMatch)
            .where(
                PendingMatch.status == PendingMatchStatus.PENDING,
                PendingMatch.created_at <= cutoff,
                intervention_lane_clause("review"),
                no_submission_hold(),
            )
            .values(
                status=PendingMatchStatus.EXPIRED,
                resolved_at=now,
                resolved_by="expiry",
            )
            .returning(PendingMatch.id)
        )
        count = len(expired.all())

        if count:
            logger.info("pending_matches_expired", count=count, max_age_days=max_age_days)

        return count

    async def has_pending_for_issue(
        self,
        session: AsyncSession,
        issue_id: int,
    ) -> bool:
        """Check if issue already has a PENDING match."""
        result = await session.execute(
            select(func.count(PendingMatch.id)).where(
                PendingMatch.issue_id == issue_id,
                PendingMatch.status == PendingMatchStatus.PENDING,
            )
        )
        return result.scalar_one() > 0


def _direct_attempt_id(pending_match: PendingMatch) -> int | None:
    details = pending_match.match_details or {}
    if details.get("source_kind") != "direct":
        return None
    attempt_id = details.get("direct_attempt_id")
    if isinstance(attempt_id, bool) or not isinstance(attempt_id, int) or attempt_id <= 0:
        raise ValueError("Pending match has an invalid direct attempt reference")
    if pending_match.download_url != f"pullbox-direct://attempt/{attempt_id}":
        raise ValueError("Pending match has an invalid direct attempt reference")
    return attempt_id


def is_direct_pending_match(pending_match: PendingMatch) -> bool:
    """Return whether a PendingMatch is the explicit direct-acquisition adapter."""
    return (pending_match.match_details or {}).get("source_kind") == "direct"


def _get_direct_runner() -> DirectRunnerLike:
    from pullbox.tasks.direct_acquisition_task import get_direct_acquisition_runner

    return get_direct_acquisition_runner()
