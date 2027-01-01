"""Explicit acquisition commands, separate from read-only snapshots and from search."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from pullbox.api.deps import DbSession, Settings
from pullbox.api.v1 import issues
from pullbox.api.v2.access import Require
from pullbox.api.v2.acquisition_reads import load_match, match_record
from pullbox.api.v2.catalog import RecordId
from pullbox.api.v2.contracts import ErrorResponse
from pullbox.composition import airdcpp
from pullbox.core.api_keys import ApiScope
from pullbox.core.exceptions import ProviderError, PullboxError, ValidationError
from pullbox.models.direct_acquisition import DirectAcquisitionAttempt
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.schemas.api_acquisition import (
    AcquisitionApproval,
    ConfirmDecision,
    DecisionReview,
    MatchDecision,
    Outcome,
    Release,
    SearchOptions,
    SearchResults,
)
from pullbox.schemas.search import RejectedResultItem, SearchResultItem
from pullbox.services import api_acquisition as acq
from pullbox.services.airdcpp_automatic_search import filter_dc_results
from pullbox.services.airdcpp_search_acquisition import acquire_dc_candidate
from pullbox.services.airdcpp_search_types import DcSearchOutcome, DcValidatedCandidate
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.direct_acquisition_planner_service import (
    DirectAcquisitionPlanningError,
    plan_direct_acquisition,
)
from pullbox.services.direct_artifact_quarantine import DirectArtifactValidationError
from pullbox.services.intervention_policy import (
    InterventionConflictError,
    InterventionSubmissionError,
    check_approval,
    check_download_target,
)
from pullbox.services.intervention_service import InterventionService
from pullbox.services.search_history import record_dc_stream
from pullbox.services.search_targets import IssueSearchTarget
from pullbox.services.submission_guard import held_download_id
from pullbox.tasks.direct_acquisition_task import get_direct_acquisition_runner

router = APIRouter()
acquire = Require(ApiScope.READ, ApiScope.ACQUISITION)
Operator = Annotated[ApiPrincipal, Depends(acquire)]
_OUTCOMES: dict[int | str, dict[str, Any]] = {
    202: {"model": Outcome, "description": "Unconfirmed. Inspect Downloads; do not resubmit."},
    502: {"model": ErrorResponse, "description": "Submission failed"},
}
_LIMIT = 200


def _choices(request: Request) -> acq.Choices:
    state = request.app.state
    if not hasattr(state, "acquisition_choices"):
        state.acquisition_choices = acq.Choices()
    store: acq.Choices = state.acquisition_choices
    return store


@contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except InterventionConflictError as exc:
        raise PullboxError(str(exc), "ACQUISITION_CONFLICT", 409) from exc
    except (
        ValueError,
        ValidationError,
        DirectAcquisitionPlanningError,
        DirectArtifactValidationError,
        IntegrityError,
    ) as exc:
        raise acq.conflict() from exc
    except (ProviderError, OSError) as exc:
        raise PullboxError(
            "Check the configured sources, client and Downloads before proceeding.",
            "ACQUISITION_UNAVAILABLE",
            503,
        ) from exc


async def _dc(session: DbSession, target: IssueSearchTarget) -> DcSearchOutcome | None:
    registry = airdcpp.get_airdcpp_supervisor_registry()
    coordinator = airdcpp.get_airdcpp_search_coordinator()
    if not registry or not coordinator:
        return None
    clients = await airdcpp.load_airdcpp_search_clients(session, registry)
    await session.commit()
    if not clients:
        return None
    outcome = await coordinator.search(clients, target, manual=True)
    return await filter_dc_results(session, target.issue_id, outcome)


def _release(item: SearchResultItem | RejectedResultItem | DcValidatedCandidate) -> Release:
    if isinstance(item, DcValidatedCandidate):
        validation = item.validation
        return Release(
            title=item.release.title,
            source="AirDC++",
            protocol="dc",
            size_bytes=item.release.size_bytes,
            confidence=validation.confidence.value,
            reason=validation.review_reason or validation.rejection_reason,
        )
    return Release(
        title=item.title,
        source=item.indexer_name,
        size_bytes=item.size_bytes,
        confidence=item.confidence,
        protocol="direct"
        if item.source_kind == "direct"
        else ("torrent" if item.is_torrent else "usenet"),
        score=item.quality_score if isinstance(item, SearchResultItem) else None,
        reason=item.match_details.review_reason
        if isinstance(item, SearchResultItem)
        else item.rejection_reason,
        coverage=item.coverage,
    )


@router.post("/issues/{issue_id}/search", openapi_extra=acquire.schema)
async def search(
    request: Request,
    response: Response,
    session: DbSession,
    settings: Settings,
    key: Operator,
    issue_id: RecordId,
    body: SearchOptions,
) -> SearchResults:
    """Run the interactive search only. Never auto-grab even high confidence results."""
    response.headers["Cache-Control"] = "no-store"
    with _errors():
        bundle = await issues._run_issue_search(session, issue_id, include_download_clients=False)
        dc = (
            await _dc(session, bundle.target)
            if body.include_dc and settings.airdcpp_enabled
            else None
        )
        await acquire(session, request.headers.get("X-API-Key"))
        if bundle.target != await acq.target(session, issue_id):
            raise acq.conflict()
        results = SearchResults(
            issue_id=issue_id,
            series_title=bundle.target.series_title,
            issue_number_text=bundle.target.effective_issue_number_text,
            publication=bundle.target.publication,
            matched=[],
            rejected=[],
            partial=False,
            search_log_id=None,
            dc="not_requested"
            if not body.include_dc
            else "unavailable"
            if dc is None
            else "partial"
            if dc.partial
            else "complete",
        )
        results.partial = results.dc in ("partial", "unavailable")
        if bundle.runtime is None and dc is None:
            results.partial = True
            return results
        log = await issues._record_manual_search(session, bundle)
        results.search_log_id = log.id
        if dc:
            await record_dc_stream(session, issue_id, log.id, dc)
        matched: list[SearchResultItem | DcValidatedCandidate] = list(bundle.matched_items)
        rejected: list[RejectedResultItem | DcValidatedCandidate] = list(bundle.rejected_items)
        if dc:
            matched.extend(dc.matched)
            rejected.extend(dc.rejected)
        results.partial |= (
            bool(log.details.get("source_warnings")) or max(len(matched), len(rejected)) > _LIMIT
        )
        try:
            await issues._check_manual_grab(session, issue_id)
            await check_download_target(session, issue_id, set(), serialize=False)
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            results.acquisition_blocked = (
                "Check Downloads or Intervention before selecting a release."
            )
        except InterventionConflictError as exc:
            results.acquisition_blocked = str(exc)
        if results.acquisition_blocked:
            results.matched = [_release(item) for item in matched[:_LIMIT]]
            results.rejected = [_release(item) for item in rejected[:_LIMIT]]
            return results
        ids = [r.direct_attempt_id for r in bundle.matched_items[:_LIMIT] if r.direct_attempt_id]
        direct = (
            {
                a.id: acq.direct_evidence(a)
                for a in await session.scalars(
                    select(DirectAcquisitionAttempt).where(
                        DirectAcquisitionAttempt.id.in_(ids),
                        DirectAcquisitionAttempt.issue_id == issue_id,
                        DirectAcquisitionAttempt.search_log_id == log.id,
                    )
                )
            }
            if ids
            else {}
        )
        for item in matched[:_LIMIT]:
            card = _release(item)
            evidence: tuple[object, ...] = ()
            if isinstance(item, SearchResultItem):
                if item.source_kind == "direct":
                    evidence = direct.get(item.direct_attempt_id or 0, ())
                    if not evidence:
                        raise acq.conflict()
                elif item.source_kind != "indexer" or not item.download_url:
                    results.partial = True
                    continue
            elif not item.validation.is_match:
                rejected.append(item)
                continue
            card.confirmation = _choices(request).offer(
                acq.Choice(key, bundle.target, log_id=log.id, candidate=item, evidence=evidence)
            )
            results.matched.append(card)
        results.rejected = [_release(r) for r in rejected[:_LIMIT]]
        return results


async def _direct(
    request: Request, session: DbSession, choice: acq.Choice, item: SearchResultItem
) -> Outcome:
    issue_id = choice.target.issue_id
    row = await acq.fresh_direct(session, item.direct_attempt_id or 0, issue_id)
    if acq.direct_evidence(row) != choice.evidence:
        raise acq.conflict()
    await acq.admit(session, choice, item.title, row, serialize=False)
    await session.commit()
    # Resolve only the selected discovery. Recheck after slow planning before any dispatch.
    plan = await plan_direct_acquisition(session, acquisition_id=row.id)
    await acquire(session, request.headers.get("X-API-Key"))
    await acq.admit(session, choice, item.title, plan.attempt)
    if plan.attempt.id != row.id or plan.attempt.replace_existing_file:
        raise acq.conflict()
    await acq.record_grab(session, choice)
    await session.commit()
    await get_direct_acquisition_runner().dispatch(
        row.id, plan.selected_artifact.id, initial_source=plan.initial_source
    )
    return Outcome(issue_id=issue_id, direct_attempt_id=row.id, state="queued")


@router.post(
    "/issues/{issue_id}/acquire", status_code=201, openapi_extra=acquire.schema, responses=_OUTCOMES
)
async def acquire_release(
    request: Request,
    response: Response,
    session: DbSession,
    key: Operator,
    issue_id: RecordId,
    body: AcquisitionApproval,
) -> Outcome:
    choice = _choices(request).take(body.confirmation, key, issue_id=issue_id)
    item = choice.candidate
    with _errors():
        if item is None:
            raise acq.conflict()
        await issues._check_manual_grab(session, issue_id)
        if isinstance(item, DcValidatedCandidate):
            await acq.admit(session, choice, item.release.title)
            download, created = await acquire_dc_candidate(
                session,
                candidate=item,
                issue_id=issue_id,
                search_log_id=choice.log_id,
                request_key=f"api-v2:{key.key_id}:{choice.log_id}:{issue_id}",
                automatic=False,
            )
            if not created:
                raise acq.conflict()
        elif item.source_kind == "direct":
            return await _direct(request, session, choice, item)
        else:
            if not item.download_url:
                raise acq.conflict()
            service = await acq.download_service(session, item.indexer_id)
            await acq.admit(session, choice, item.title)
            download = await service.grab_release(
                session,
                issue_id=issue_id,
                download_url=item.download_url,
                title=item.title,
                indexer_name=item.indexer_name,
                indexer_id=item.indexer_id,
                is_torrent=item.is_torrent,
                file_size=item.size_bytes,
                replace_existing_file=False,
            )
        result = await acq.result(session, download)
        if result.state == "unconfirmed":
            response.status_code = 202
        else:
            await acq.record_grab(session, choice)
        await session.commit()
        return result


@router.post("/intervention/{match_id}/preview", openapi_extra=acquire.schema)
async def preview_decision(
    request: Request,
    response: Response,
    session: DbSession,
    key: Operator,
    match_id: RecordId,
    body: MatchDecision,
) -> DecisionReview:
    response.headers["Cache-Control"] = "no-store"
    row = await load_match(session, match_id)
    target = await acq.target(session, row.issue_id)
    card = match_record(row, target.publication)
    if body.action not in card.actions:
        raise acq.conflict()
    evidence = await acq.decision_evidence(session, row)
    if body.action == "approve":
        with _errors():
            await check_approval(session, row)
    choice = acq.Choice(key, target, action=body.action, match_id=match_id, evidence=evidence)
    effect = {
        "approve": "Request a new download for this issue only. Never replace an owned file.",
        "reject": "Reject this release for this issue only.",
        "blocklist": "Block this release across the library.",
    }
    return DecisionReview(
        action=body.action,
        effect=effect[body.action],
        match=card,
        confirmation=_choices(request).offer(choice),
    )


@router.post("/intervention/{match_id}/confirm", openapi_extra=acquire.schema, responses=_OUTCOMES)
async def confirm_decision(
    request: Request,
    response: Response,
    session: DbSession,
    key: Operator,
    match_id: RecordId,
    body: ConfirmDecision,
) -> Outcome:
    choice = _choices(request).take(body.confirmation, key, match_id=match_id, action=body.action)
    with _errors():
        # Serialize competing confirmations on both SQLite and PostgreSQL.
        await session.execute(
            update(PendingMatch)
            .where(PendingMatch.id == match_id, PendingMatch.status == PendingMatchStatus.PENDING)
            .values(updated_at=PendingMatch.updated_at)
        )
        row = await load_match(session, match_id)
        await acq.verify(session, choice)
        if body.action not in match_record(
            row, choice.target.publication
        ).actions or choice.evidence != await acq.decision_evidence(session, row):
            raise acq.conflict()
        if body.action != "approve":
            blocked = await InterventionService().reject_match(
                session, match_id, blocklist=body.action == "blocklist"
            )
            return Outcome(issue_id=row.issue_id, state="blocklisted" if blocked else "rejected")
        service = None
        if row.match_details.get("source_kind") not in ("dc", "direct"):
            service = await acq.download_service(session, row.indexer_id)
        try:
            submitted = await InterventionService(download_service=service).approve_match(
                session, match_id
            )
        except InterventionSubmissionError as exc:
            held = await held_download_id(session, choice.target.issue_id)
            if not held:
                raise acq.submission_failed() from exc
            response.status_code = 202
            return Outcome(issue_id=choice.target.issue_id, download_id=held, state="unconfirmed")
        outcome = await acq.result(session, submitted)
        await session.commit()
        return outcome
