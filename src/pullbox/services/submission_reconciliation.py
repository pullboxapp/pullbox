"""Read-only client discovery and guarded adoption of an unconfirmed transfer."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import func, select, update
from sqlalchemy.orm import lazyload

from pullbox.core.torrent_metadata import magnet_info_hashes
from pullbox.models.client import DownloadClientConfig
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.providers.base import ReviewedNZBClient
from pullbox.services.download_operation_progress import project_download_operation_progress
from pullbox.services.download_service import ReviewSubmissionFailure
from pullbox.services.intervention_policy import InterventionConflictError, check_download_target
from pullbox.services.submission_guard import (
    AUTO_WINDOW,
    awaiting_client,
    download_identity,
    is_submission_hold,
    recovery_status,
)
from pullbox.services.submission_history import record_recovery

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from pullbox.providers.base import DownloadStatus, ProviderRegistry

logger = structlog.get_logger(__name__)
_USABLE = {"queued", "downloading", "paused", "finalizing", "completed", "seeding"}


class ClientCheckError(Exception):
    """Safe explanation for a manual client check."""


@dataclass(frozen=True)
class Hold:
    download_id: int
    review_id: int | None
    issue_id: int
    client_id: int
    client_type: DownloadClientType
    title: str
    url: str = field(repr=False)
    endpoint: str = field(repr=False)
    reference: str | None
    hashes: frozenset[str]
    manual: bool
    created_at: datetime
    retry: bool = False
    replacement: str | None = None


@dataclass(frozen=True)
class ClientMatch:
    status: DownloadStatus
    verified: bool
    choice: str


async def forget_hold(session: AsyncSession, download_id: int) -> None:
    review = await session.scalar(
        select(PendingMatch)
        .options(lazyload("*"))
        .where(
            PendingMatch.status == PendingMatchStatus.PENDING,
            PendingMatch.match_details["submission_hold"]["download_id"].as_integer()
            == download_id,
        )
    )
    if review:
        review.match_details = {
            k: v for k, v in review.match_details.items() if k != "submission_hold"
        }


async def held_submissions(session: AsyncSession, download_id: int | None = None) -> list[Hold]:
    holds, _ = await _reservations(session, download_id)
    return holds


async def _reservations(
    session: AsyncSession, download_id: int | None = None
) -> tuple[list[Hold], dict[int, DownloadHistory]]:
    """Keep invalid reservations visible without letting them authorize client access."""
    query = (
        select(DownloadHistory, PendingMatch, DownloadClientConfig.url)
        .options(lazyload("*"))
        .outerjoin(
            DownloadClientConfig,
            (DownloadClientConfig.id == DownloadHistory.download_client_config_id)
            & DownloadClientConfig.enabled.is_(True)
            & (DownloadClientConfig.client_type == DownloadHistory.download_client),
        )
        .outerjoin(
            PendingMatch,
            (PendingMatch.issue_id == DownloadHistory.issue_id)
            & (
                DownloadHistory.submission_hold.is_(None)
                | (DownloadHistory.submission_hold["review_id"].as_integer() == PendingMatch.id)
            )
            & (PendingMatch.status == PendingMatchStatus.PENDING)
            & (PendingMatch.release_title == DownloadHistory.title)
            & (PendingMatch.download_url == DownloadHistory.download_url),
        )
        .where(
            DownloadHistory.state == DownloadState.QUEUED,
            (DownloadHistory.error_message == ReviewSubmissionFailure.UNCONFIRMED)
            | DownloadHistory.submission_hold.is_not(None),
            DownloadHistory.external_id.is_(None),
        )
        .execution_options(populate_existing=True)
    )
    if download_id is not None:
        query = query.where(DownloadHistory.id == download_id)
    else:
        query = query.with_for_update(of=DownloadHistory)
    matches: dict[int, list[Hold]] = defaultdict(list)
    reservations: dict[int, DownloadHistory] = {}
    for download, review, endpoint in await session.execute(query):
        if not is_submission_hold(download):
            continue
        reservations[download.id] = download
        if (
            not endpoint
            or not download.download_client_config_id
            or (download_id is not None and awaiting_client(download))
        ):
            continue
        kind = download.download_client
        if download.protocol != kind.acquisition_protocol:
            continue
        started = download.created_at
        replacement = None
        retry = False
        details = download.submission_hold
        if review is not None:
            if (
                review.is_torrent != kind.is_torrent
                or review.indexer_id != download.indexer_id
                or review.file_size != download.file_size
            ):
                continue
            pointer = review.match_details.get("submission_hold")
            if details is None:
                # Existing approvals stored the evidence on the review only.
                details = pointer
            elif (
                not isinstance(pointer, dict)
                or pointer.get("download_id") != download.id
                or not details.get("reference")
                or pointer.get("reference") != details["reference"]
            ):
                continue
        elif not details or "review_id" in details:
            continue
        if download.submission_hold is not None:
            details = download.submission_hold
            if not isinstance(details, dict) or details.get("identity") != download_identity(
                download
            ):
                continue
            retry = details.get("retry") is True
            if retry or review is None:
                try:
                    started = datetime.fromisoformat(str(details.get("started")))
                except ValueError:
                    continue
                if started.tzinfo is None:
                    continue
            if download.replace_existing_file:
                original = details.get("replacement")
                if not isinstance(original, str) or not original:
                    continue
                replacement = original
        if details is not None and (
            not isinstance(details, dict)
            or details.get("download_id") != download.id
            or details.get("client_id") != download.download_client_config_id
            or details.get("endpoint") != hashlib.sha256(endpoint.encode()).hexdigest()
        ):
            continue
        # Older approvals have no durable review pointer. Never infer one from a title alone.
        details = details or {}
        reference = details.get("reference")
        stored_hashes = details.get("hashes", [])
        if (
            (reference is not None and not isinstance(reference, str))
            or not isinstance(stored_hashes, list)
            or not all(isinstance(value, str) for value in stored_hashes)
        ):
            continue
        hashes = frozenset(stored_hashes) or magnet_info_hashes(download.download_url)
        matches[download.id].append(
            Hold(
                download.id,
                review.id if review else None,
                download.issue_id,
                download.download_client_config_id,
                kind,
                download.title,
                download.download_url,
                endpoint,
                reference,
                hashes,
                bool(details.get("manual")) or not details or awaiting_client(download),
                started,
                retry,
                replacement,
            )
        )
    return [rows[0] for rows in matches.values() if len(rows) == 1], reservations


async def client_snapshot(registry: ProviderRegistry, hold: Hold) -> list[DownloadStatus]:
    client = registry.get_download_client(hold.client_id)
    if client is None or client.client_type != hold.client_type.value:
        raise ClientCheckError(
            "The original client is unavailable. Check Download Clients in Settings."
        )
    try:
        queue = await client.get_queue()
        if hold.client_type.is_usenet:
            if not isinstance(client, ReviewedNZBClient):
                raise ClientCheckError("The original client cannot verify its history.")
            queue = [*queue, *await client.get_recent_history()]
        return queue
    except Exception as exc:
        logger.warning(
            "submission_check_unavailable", client_id=hold.client_id, error_type=type(exc).__name__
        )
        raise ClientCheckError(
            "Could not check the original client. The download is still on hold."
        ) from None


def client_matches(hold: Hold, snapshot: list[DownloadStatus]) -> list[ClientMatch]:
    # Queue -> history can race the two reads. Use the later history state for that ID.
    jobs = {item.external_id: item for item in snapshot if isinstance(item.external_id, str)}
    matches = []
    for identity, item in jobs.items():
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,255}", identity):
            continue
        if hold.client_type.is_torrent:
            if not re.fullmatch(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})", identity):
                continue
            verified = identity.lower() in hold.hashes
            if hold.hashes and not verified:
                continue
        else:
            if hold.client_type == DownloadClientType.NZBGET and not re.fullmatch(
                "[1-9][0-9]*", identity
            ):
                continue
            verified = bool(hold.reference and item.submission_reference == hold.reference)
            if item.submission_reference and not verified:
                continue
        if not verified and (
            not isinstance(item.title, str)
            or item.title.strip().casefold().removesuffix(".nzb")
            != hold.title.strip().casefold().removesuffix(".nzb")
        ):
            continue
        # Bind the selection to this hold and client item, not its position in a changing list.
        key = (
            hold.download_id,
            hold.review_id,
            hold.created_at,
            hold.client_id,
            hold.endpoint,
            hold.title,
            hold.url,
            hold.reference,
            identity,
            item.title,
            item.size_bytes,
            item.submission_reference,
        )
        matches.append(ClientMatch(item, verified, hashlib.sha256(repr(key).encode()).hexdigest()))
    return matches


def usable(match: ClientMatch) -> bool:
    return match.status.state in _USABLE and not match.status.error_message


async def _claim_hold(session: AsyncSession, hold: Hold) -> bool:
    """Serialize automatic checks, manual decisions and clearing a reservation."""
    # Serialize competing adopters of one remote ID, including on SQLite.
    client = await session.scalar(
        select(DownloadClientConfig.id)
        .where(
            DownloadClientConfig.id == hold.client_id,
            DownloadClientConfig.enabled.is_(True),
            DownloadClientConfig.url == hold.endpoint,
        )
        .with_for_update()
    )
    if not client:
        return False
    claimed = await session.scalar(
        update(DownloadHistory)
        .where(
            DownloadHistory.id == hold.download_id,
            DownloadHistory.state == DownloadState.QUEUED,
            DownloadHistory.external_id.is_(None),
        )
        .values(updated_at=DownloadHistory.updated_at)
        .returning(DownloadHistory.id)
    )
    return bool(claimed) and await held_submissions(session, hold.download_id) == [hold]


async def reconnect(session: AsyncSession, hold: Hold, match: ClientMatch, *, manual: bool) -> bool:
    """Claim the held row, then revalidate the review, issue and client in one transaction."""
    if not usable(match) or (not manual and (not match.verified or hold.manual)):
        return False
    if not await _claim_hold(session, hold):
        return False
    external_id = match.status.external_id
    in_use = await session.scalar(
        select(DownloadHistory.id).where(
            DownloadHistory.download_client == hold.client_type,
            (DownloadHistory.download_client_config_id == hold.client_id)
            | DownloadHistory.download_client_config_id.is_(None),
            func.lower(DownloadHistory.external_id) == external_id.lower(),
        )
    )
    if in_use is not None:
        return False
    review = await session.get_one(PendingMatch, hold.review_id) if hold.review_id else None
    try:
        await check_download_target(
            session,
            hold.issue_id,
            {hold.title},
            pending=review,
            reconnecting=hold.download_id,
            retry=hold.retry,
            replacement=hold.replacement,
        )
    except InterventionConflictError:
        logger.info(
            "submission_review_changed", download_id=hold.download_id, issue_id=hold.issue_id
        )
        return False
    row = await session.get_one(DownloadHistory, hold.download_id)
    row.state = DownloadState.SENT
    row.external_id = external_id
    row.sent_at = hold.created_at
    row.error_message = row.next_retry_at = None
    row.max_retries = 0
    (await session.get_one(Issue, hold.issue_id)).status = IssueStatus.DOWNLOADING
    row.submission_hold = None
    record_recovery(row, "manual" if manual else "automatic", verified=match.verified)
    if review is not None:
        details = dict(review.match_details)
        details.pop("submission_hold", None)
        details["resolution_reason"] = "download_reconnected"
        review.match_details = details
        review.status = PendingMatchStatus.APPROVED
        review.resolved_at = datetime.now(UTC)
        review.resolved_by = "user" if manual else "system"
    await project_download_operation_progress(session, row)
    logger.info(
        "submission_reconnected",
        download_id=row.id,
        issue_id=hold.issue_id,
        client_id=hold.client_id,
        pending_id=hold.review_id,
        manual=manual,
    )
    return True


async def _record_check(
    session: AsyncSession, hold: Hold, result: str, *, manual: bool = False
) -> None:
    if not await _claim_hold(session, hold):
        return
    row = await session.get_one(DownloadHistory, hold.download_id)
    details = row.submission_hold
    if hold.review_id:
        review = await session.get_one(PendingMatch, hold.review_id)
        pointer = review.match_details["submission_hold"]
        if not details:
            # Upgrade a verified pre-reservation approval without starting a new check window.
            details = {
                **pointer,
                "identity": download_identity(row),
                "review_id": hold.review_id,
                "started": hold.created_at.isoformat(),
            }
        if manual:
            review.match_details = {
                **review.match_details,
                "submission_hold": {**pointer, "manual": True},
            }
    row.submission_hold = {
        **(details or {}),
        "manual": manual,
        "check_result": result,
        "last_checked": datetime.now(UTC).isoformat(),
    }
    await project_download_operation_progress(session, row)


async def _project_stopped_checks(
    session: AsyncSession,
    rows: dict[int, DownloadHistory],
    eligible: set[int],
) -> None:
    """Refresh stopped states once, including after restart or a disabled client."""
    from pullbox.models.operation_progress import OperationProgress, OperationProgressType

    if not rows:
        return
    phases = dict(
        (
            await session.execute(
                select(OperationProgress.operation_key, OperationProgress.phase).where(
                    OperationProgress.operation_type == OperationProgressType.DOWNLOAD,
                    OperationProgress.operation_key.in_([str(key) for key in rows]),
                )
            )
        )
        .tuples()
        .all()
    )
    for key, row in rows.items():
        if awaiting_client(row):
            continue
        if (
            key not in eligible
            and row.submission_hold
            and not row.submission_hold.get("manual")
            and row.submission_hold.get("check_result") != "unverified"
        ):
            row.submission_hold = {**row.submission_hold, "check_result": "unverified"}
        status = recovery_status(row)
        if (
            status
            and status.needs_review
            and phases.get(str(key)) != status.label.lower().replace(" ", "_")
        ):
            await project_download_operation_progress(session, row)


async def reconcile_submissions(
    factory: async_sessionmaker[AsyncSession], registry: ProviderRegistry | None
) -> int:
    grouped: dict[int, list[Hold]] = defaultdict(list)
    cutoff = datetime.now(UTC) - AUTO_WINDOW
    async with factory.begin() as session:
        holds, reservations = await _reservations(session)
        if registry is None:
            await _project_stopped_checks(session, reservations, set())
            return 0
        for hold in holds:
            # Old reservations still matter when two attempts share the same torrent.
            if hold.created_at >= cutoff and not hold.manual and (hold.hashes or hold.reference):
                grouped[hold.client_id].append(hold)
                reservations.pop(hold.download_id)
        await _project_stopped_checks(session, reservations, {h.download_id for h in holds})
    recovered = 0
    for group in grouped.values():
        try:
            snapshot = await client_snapshot(registry, group[0])
        except ClientCheckError:
            for hold in group:
                async with factory.begin() as session:
                    await _record_check(session, hold, "unavailable")
            continue
        for hold in group:
            matches = [m for m in client_matches(hold, snapshot) if m.verified]
            if not matches:
                async with factory.begin() as session:
                    await _record_check(session, hold, "missing")
                continue
            shared = any(
                other != hold
                and (
                    other.hashes & hold.hashes
                    or (hold.reference and hold.reference == other.reference)
                )
                for other in holds
                if other.client_id == hold.client_id
            )
            if len(matches) != 1 or shared or not usable(matches[0]):
                # A later disappearance must not turn an ambiguous snapshot into proof.
                reason = "shared" if shared else "multiple" if len(matches) != 1 else "unusable"
                async with factory.begin() as session:
                    await _record_check(session, hold, reason, manual=True)
                logger.info(
                    "submission_needs_review",
                    download_id=hold.download_id,
                    client_id=hold.client_id,
                    matches=len(matches),
                )
                continue
            async with factory.begin() as session:
                if await reconnect(session, hold, matches[0], manual=False):
                    recovered += 1
                else:
                    await _record_check(session, hold, "conflict", manual=True)
    return recovered
