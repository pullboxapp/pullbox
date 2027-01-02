"""One-use release choices. Private source locators never leave this process."""

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from secrets import token_urlsafe
from time import monotonic
from typing import Protocol

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.composition import services
from pullbox.core.exceptions import PullboxError
from pullbox.models.direct_acquisition import DirectAcquisitionAttempt, DirectAcquisitionState
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.indexer import IndexerConfig
from pullbox.models.pending_match import PendingMatch
from pullbox.models.search_log import SearchLog, SearchType
from pullbox.schemas.api_acquisition import Action, Outcome
from pullbox.schemas.search import SearchResultItem
from pullbox.services.airdcpp_search_types import DcValidatedCandidate
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.download_service import DownloadService
from pullbox.services.intervention_policy import check_download_target
from pullbox.services.search_targets import IssueSearchTarget, load_issue_search_target
from pullbox.services.submission_guard import is_submission_hold


def conflict() -> PullboxError:
    return PullboxError(
        "The choice expired or changed. Check Downloads and review again.",
        "ACQUISITION_CONFLICT",
        409,
    )


@dataclass(frozen=True)
class Choice:
    key: ApiPrincipal
    target: IssueSearchTarget
    action: Action = "approve"
    match_id: int | None = None
    log_id: int | None = None
    candidate: SearchResultItem | DcValidatedCandidate | None = field(default=None, repr=False)
    evidence: tuple[object, ...] = field(default=(), repr=False)
    created: float = field(default_factory=lambda: monotonic())


class _Timed(Protocol):
    @property
    def created(self) -> float: ...


class ReviewStore[T: _Timed]:
    """Consume before awaiting. Expiration, eviction or restart requires a fresh review."""

    def __init__(self) -> None:
        self.items: OrderedDict[str, T] = OrderedDict()

    def offer(self, choice: T) -> str:
        while self.items and (
            len(self.items) >= 2048 or next(iter(self.items.values())).created <= monotonic() - 600
        ):
            self.items.popitem(last=False)
        token = token_urlsafe(32)
        self.items[token] = choice
        return token

    def consume(self, token: str, accepts: Callable[[T], bool]) -> T | None:
        choice = self.items.get(token)
        if choice is None or not accepts(choice):
            return None
        del self.items[token]
        return choice if choice.created > monotonic() - 600 else None


class Choices(ReviewStore[Choice]):
    def take(
        self,
        token: str,
        key: ApiPrincipal,
        *,
        action: Action = "approve",
        match_id: int | None = None,
        issue_id: int | None = None,
    ) -> Choice:
        choice = self.consume(
            token,
            lambda item: (
                item.key == key
                and item.match_id == match_id
                and item.action == action
                and (issue_id is None or issue_id == item.target.issue_id)
            ),
        )
        if choice is None:
            raise conflict()
        return choice


def direct_evidence(row: DirectAcquisitionAttempt) -> tuple[object, ...]:
    return (
        row.id,
        row.issue_id,
        row.provider_config_id,
        row.provider_identity,
        row.provider_candidate_id,
        row.search_log_id,
        row.candidate_snapshot,
        row.requested_coverage,
        row.plan_revision,
        row.state,
        row.updated_at,
    )


def match_evidence(row: PendingMatch) -> tuple[object, ...]:
    return (
        row.id,
        row.issue_id,
        row.release_title,
        row.download_url,
        row.match_details,
        row.indexer_id,
        row.is_torrent,
        row.file_size,
        row.confidence,
        row.status,
        row.created_at,
        row.updated_at,
    )


async def fresh_direct(
    session: AsyncSession, attempt_id: int, issue_id: int, *, review: bool = False
) -> DirectAcquisitionAttempt:
    row = await session.get(DirectAcquisitionAttempt, attempt_id, populate_existing=True)
    if (
        not row
        or row.issue_id != issue_id
        or row.replace_existing_file
        or row.retry_count
        or row.plan_revision
    ):
        raise conflict()
    if (
        review
        and row.state == DirectAcquisitionState.INTERVENTION
        and row.failure_code == "semantic_review_required"
    ):
        return row
    if row.state != DirectAcquisitionState.DISCOVERED or row.failure_class:
        raise conflict()
    return row


async def decision_evidence(session: AsyncSession, row: PendingMatch) -> tuple[object, ...]:
    evidence = match_evidence(row)
    if row.match_details.get("source_kind") == "direct":
        attempt_id = row.match_details.get("direct_attempt_id")
        if (
            type(attempt_id) is not int
            or row.download_url != f"pullbox-direct://attempt/{attempt_id}"
        ):
            raise conflict()
        evidence += direct_evidence(
            await fresh_direct(session, attempt_id, row.issue_id, review=True)
        )
    return evidence


async def target(session: AsyncSession, issue_id: int) -> IssueSearchTarget:
    current = await load_issue_search_target(session, issue_id)
    if not current:
        raise conflict()
    return current


async def verify(session: AsyncSession, choice: Choice) -> None:
    issue_id = choice.target.issue_id
    if choice.created <= monotonic() - 600 or choice.target != await target(session, issue_id):
        raise conflict()
    if choice.log_id is not None and not await session.scalar(
        select(SearchLog.id).where(
            SearchLog.id == choice.log_id,
            SearchLog.issue_id == issue_id,
            SearchLog.search_type == SearchType.MANUAL,
        )
    ):
        raise conflict()


async def admit(
    session: AsyncSession,
    choice: Choice,
    title: str,
    attempt: DirectAcquisitionAttempt | None = None,
    *,
    serialize: bool = True,
) -> None:
    titles = {title}
    if attempt:
        raw = attempt.candidate_snapshot.get("raw_title")
        if isinstance(raw, str) and raw:
            titles.add(raw)
    await check_download_target(
        session, choice.target.issue_id, titles, attempt=attempt, serialize=serialize
    )
    await verify(session, choice)


async def download_service(session: AsyncSession, indexer_id: int | None) -> DownloadService:
    if indexer_id is not None and not await session.scalar(
        select(IndexerConfig.id).where(
            IndexerConfig.id == indexer_id,
            IndexerConfig.enabled.is_(True),
            IndexerConfig.manager_available.is_(True),
        )
    ):
        raise conflict()
    built = await services.build_domain_download_service(session)
    if not built:
        raise PullboxError("No download client configured.", "CLIENT_UNAVAILABLE", 503)
    return built[0]


async def record_grab(session: AsyncSession, choice: Choice) -> None:
    await session.execute(
        update(SearchLog)
        .where(
            SearchLog.id == choice.log_id,
            SearchLog.issue_id == choice.target.issue_id,
        )
        .values(results_grabbed=SearchLog.results_grabbed + 1)
    )


async def result(session: AsyncSession, row: DownloadHistory | DirectAcquisitionAttempt) -> Outcome:
    if isinstance(row, DirectAcquisitionAttempt):
        return Outcome(issue_id=row.issue_id, direct_attempt_id=row.id, state=row.state)
    if row.state == DownloadState.FAILED:
        await session.commit()
        raise submission_failed()
    return Outcome(
        issue_id=row.issue_id,
        download_id=row.id,
        state="unconfirmed" if is_submission_hold(row) else row.state,
    )


def submission_failed() -> PullboxError:
    return PullboxError(
        "The client did not accept this release. Check Downloads history.", "SUBMISSION_FAILED", 502
    )
