"""Read-only client discovery and guarded adoption of an existing reviewed transfer."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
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
from pullbox.services.intervention_policy import InterventionConflictError, check_approval

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from pullbox.providers.base import DownloadStatus, ProviderRegistry

logger = structlog.get_logger(__name__)
_AUTO_WINDOW = timedelta(minutes=30)
_USABLE = {"queued", "downloading", "paused", "finalizing", "completed", "seeding"}


class ClientCheckError(Exception):
    """Safe explanation for a manual client check."""


@dataclass(frozen=True)
class Hold:
    download_id: int
    review_id: int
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


@dataclass(frozen=True)
class ClientMatch:
    status: DownloadStatus
    verified: bool
    choice: str


def is_submission_hold(download: DownloadHistory) -> bool:
    return (
        download.state == DownloadState.QUEUED
        and download.error_message == ReviewSubmissionFailure.UNCONFIRMED
        and not download.external_id
        and download.download_client not in {DownloadClientType.DIRECT, DownloadClientType.AIRDCPP}
    )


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
    query = (
        select(DownloadHistory, PendingMatch, DownloadClientConfig.url)
        .options(lazyload("*"))
        .join(
            DownloadClientConfig,
            DownloadClientConfig.id == DownloadHistory.download_client_config_id,
        )
        .join(PendingMatch, PendingMatch.issue_id == DownloadHistory.issue_id)
        .where(
            DownloadHistory.state == DownloadState.QUEUED,
            DownloadHistory.error_message == ReviewSubmissionFailure.UNCONFIRMED,
            DownloadHistory.external_id.is_(None),
            DownloadClientConfig.enabled.is_(True),
            DownloadClientConfig.client_type == DownloadHistory.download_client,
            PendingMatch.status == PendingMatchStatus.PENDING,
            PendingMatch.release_title == DownloadHistory.title,
            PendingMatch.download_url == DownloadHistory.download_url,
        )
        .execution_options(populate_existing=True)
    )
    if download_id is not None:
        query = query.where(DownloadHistory.id == download_id)
    else:
        query = query.where(DownloadHistory.created_at >= datetime.now(UTC) - _AUTO_WINDOW)
    matches: dict[int, list[Hold]] = defaultdict(list)
    for download, review, endpoint in await session.execute(query):
        if not is_submission_hold(download) or not download.download_client_config_id:
            continue
        kind = download.download_client
        if (
            review.is_torrent != kind.is_torrent
            or download.protocol != kind.acquisition_protocol
            or review.indexer_id != download.indexer_id
            or review.file_size != download.file_size
        ):
            continue
        details = review.match_details.get("submission_hold")
        if details is not None and (
            not isinstance(details, dict)
            or details.get("download_id") != download.id
            or details.get("client_id") != download.download_client_config_id
            or details.get("endpoint") != hashlib.sha256(endpoint.encode()).hexdigest()
        ):
            continue
        # Older approvals have no durable review pointer. Never infer one from a title alone.
        details = details or {}
        hashes = frozenset(details.get("hashes", ())) or magnet_info_hashes(download.download_url)
        matches[download.id].append(
            Hold(
                download.id,
                review.id,
                download.issue_id,
                download.download_client_config_id,
                kind,
                download.title,
                download.download_url,
                endpoint,
                details.get("reference"),
                hashes,
                bool(details.get("manual")) or not details,
                download.created_at,
            )
        )
    return [rows[0] for rows in matches.values() if len(rows) == 1]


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
    review = await session.get_one(PendingMatch, hold.review_id)
    try:
        await check_approval(session, review, serialize=True, reconnecting=hold.download_id)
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
    review.match_details = {k: v for k, v in review.match_details.items() if k != "submission_hold"}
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


async def reconcile_submissions(
    factory: async_sessionmaker[AsyncSession], registry: ProviderRegistry
) -> int:
    async with factory() as session:
        holds = await held_submissions(session)
    grouped: dict[int, list[Hold]] = defaultdict(list)
    for hold in holds:
        if not hold.manual and (hold.hashes or hold.reference):
            grouped[hold.client_id].append(hold)
    recovered = 0
    for group in grouped.values():
        try:
            snapshot = await client_snapshot(registry, group[0])
        except ClientCheckError:
            continue
        for hold in group:
            matches = [m for m in client_matches(hold, snapshot) if m.verified]
            if not matches:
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
                async with factory.begin() as session:
                    if await _claim_hold(session, hold):
                        review = await session.get_one(PendingMatch, hold.review_id)
                        details = review.match_details.get("submission_hold")
                        if details:
                            review.match_details = {
                                **review.match_details,
                                "submission_hold": {**details, "manual": True},
                            }
                logger.info(
                    "submission_needs_review",
                    download_id=hold.download_id,
                    client_id=hold.client_id,
                    matches=len(matches),
                )
                continue
            async with factory.begin() as session:
                recovered += int(await reconnect(session, hold, matches[0], manual=False))
    return recovered
