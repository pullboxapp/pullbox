"""Download service — orchestrates sending releases to download clients."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING
from uuid import uuid4

import structlog
from sqlalchemy import select

from pullbox.core.acquisition import AcquisitionProtocol
from pullbox.core.events import DownloadFailed, DownloadStarted, EventBus
from pullbox.core.exceptions import NotFoundError, ProviderError, ValidationError
from pullbox.core.torrent_metadata import magnet_info_hashes, torrent_info_hashes
from pullbox.models.client import DownloadClientConfig
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.issue import Issue, IssueStatus
from pullbox.providers.base import DownloadClientError, ReviewedNZBClient
from pullbox.services.download_history_classification import (
    DOWNLOAD_QUEUE_STATES,
    download_history_clause,
    retry_barriers,
)
from pullbox.services.download_operation_progress import project_download_operation_progress
from pullbox.services.submission_guard import UNCONFIRMED as HOLD_MESSAGE
from pullbox.services.submission_guard import (
    SubmissionHeldError,
    check_submission_slot,
    claim_response,
    reserve_handoff,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.pending_match import PendingMatch
    from pullbox.providers.base import DownloadClient, ProviderRegistry, ReleaseResult

logger = structlog.get_logger(__name__)


class ReviewSubmissionFailure(StrEnum):
    """Safe messages for a download handoff, never raw provider responses."""

    SOURCE = "Could not retrieve the release from the indexer. Try again or find another result."
    REFUSED = "The download client refused this release. Check the client before trying again."
    UNCONFIRMED = HOLD_MESSAGE
    FAILED = "The download could not be submitted. Check Downloads before trying again."


class DownloadService:
    """Manages sending releases to download clients and tracking progress.

    Args:
        registry: Provider registry for accessing download clients.
        event_bus: For emitting download lifecycle events.
    """

    def __init__(
        self,
        registry: ProviderRegistry,
        event_bus: EventBus,
    ) -> None:
        self._registry = registry
        self._event_bus = event_bus

    async def send_to_client(
        self,
        session: AsyncSession,
        release: ReleaseResult,
        issue_id: int,
        indexer_id: int | None = None,
        *,
        replace_existing_file: bool = False,
        review: PendingMatch | None = None,
    ) -> DownloadHistory:
        """Send a release to the appropriate download client.

        Routes NZB releases to the NZB client (SABnzbd) and torrent
        releases to the torrent client (qBittorrent).
        """
        log = logger.bind(
            issue_id=issue_id,
            title=release.title,
            protocol=release.protocol.value,
        )
        log.info("download_send_start")

        if indexer_id is None:
            indexer_id = release.indexer_id

        # Select the appropriate client
        client = self._select_client(release.protocol)
        if not client:
            raise ProviderError(
                "download",
                f"No {release.protocol.value} download client configured",
            )

        # Record which client will handle this download
        await check_submission_slot(session, issue_id)
        client_type = DownloadClientType(client.client_type)
        config = await self._persisted_config_for_client(session, client)
        client_config_id = config.id if config else None
        download = DownloadHistory(
            issue_id=issue_id,
            indexer_id=indexer_id,
            title=release.title,
            download_url=release.download_url,
            download_client=client_type,
            protocol=release.protocol,
            download_client_config_id=client_config_id,
            state=DownloadState.QUEUED,
            file_size=release.size_bytes,
            replace_existing_file=replace_existing_file,
        )
        session.add(download)
        await session.flush()

        await self._handoff(session, download, client, config, review=review)
        await project_download_operation_progress(session, download)
        if download.state == DownloadState.SENT:
            await self._event_bus.emit(
                DownloadStarted(download_id=download.id, issue_id=issue_id, client_type=client_type)
            )
        elif download.state == DownloadState.FAILED:
            await self._event_bus.emit(
                DownloadFailed(
                    download_id=download.id,
                    issue_id=issue_id,
                    error=download.error_message or ReviewSubmissionFailure.FAILED,
                )
            )
        return download

    async def _handoff(
        self,
        session: AsyncSession,
        download: DownloadHistory,
        client: DownloadClient,
        config: DownloadClientConfig | None,
        *,
        review: PendingMatch | None = None,
        retry: bool = False,
        claim_retry: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Only explicit refusal or failure before the add may permit another source."""
        log = logger.bind(
            download_id=download.id,
            issue_id=download.issue_id,
            client_type=download.download_client.value,
            retry=retry,
        )
        hashes: set[str] = set()
        reference = uuid4().hex
        retry_limit = 0 if claim_retry else download.max_retries
        evidence: dict[str, object] = {
            "download_id": download.id,
            "client_id": download.download_client_config_id,
            "endpoint": hashlib.sha256(config.url.encode()).hexdigest() if config else None,
            "reference": reference,
        }
        reserved = False

        async def reserve() -> None:
            nonlocal reserved
            if claim_retry:
                # Recheck the exact review after any descriptor lookup, before the durable hold.
                await claim_retry()
                self._prepare_retry(download, automatic=False)
            evidence["hashes"] = sorted(hashes)
            if review is not None:
                evidence["review_id"] = review.id
                review.match_details = {
                    **review.match_details,
                    "submission_hold": {"download_id": download.id, "reference": reference},
                }
            await reserve_handoff(session, download, evidence, retry=retry)
            reserved = True

        failure = None
        external_id = None
        try:
            if download.protocol is AcquisitionProtocol.TORRENT:
                external_id = await self.add_torrent_to_client(
                    client,
                    url=download.download_url,
                    title=download.title,
                    indexer_id=download.indexer_id,
                    download_id=download.id,
                    reviewed=True,
                    expected_hashes=hashes,
                    before_send=reserve,
                )
            elif download.protocol is AcquisitionProtocol.USENET:
                await reserve()
                if isinstance(client, ReviewedNZBClient):
                    external_id = await client.add_reviewed_nzb(
                        download.download_url, download.title, reference
                    )
                else:
                    external_id = await client.add_nzb(download.download_url, download.title)
            else:
                raise ProviderError("download", "Unsupported acquisition protocol")
            if (
                not isinstance(external_id, str)
                or not external_id.strip()
                or len(external_id) > 255
            ):
                raise DownloadClientError("Client did not return a transfer ID")
        except Exception as exc:
            if claim_retry and not reserved:
                raise
            submission = exc.submission if isinstance(exc, DownloadClientError) else "unknown"
            if submission == "source":
                failure = ReviewSubmissionFailure.SOURCE
            elif submission == "refused":
                failure = ReviewSubmissionFailure.REFUSED
            elif not reserved:
                # Reservation/database errors must propagate, never masquerade as a refusal.
                raise
            else:
                log.warning("download_submission_unconfirmed", error_type=type(exc).__name__)
                failure = ReviewSubmissionFailure.UNCONFIRMED
            if failure != ReviewSubmissionFailure.UNCONFIRMED:
                log.warning(
                    "download_submission_failed", reason=submission, error_type=type(exc).__name__
                )

        if reserved and not await claim_response(session, download, reference, review=review):
            log.info("download_submission_superseded")
            raise SubmissionHeldError("The request changed. Check Downloads before trying again.")
        download.error_message = failure
        if failure == ReviewSubmissionFailure.UNCONFIRMED:
            download.max_retries = 0
            return
        if reserved:
            download.submission_hold = None
            download.max_retries = retry_limit
            if review is not None:
                review.match_details = {
                    k: v for k, v in review.match_details.items() if k != "submission_hold"
                }

        if failure:
            download.state = DownloadState.FAILED
            return

        download.external_id = external_id
        download.state = DownloadState.SENT
        download.sent_at = datetime.now(UTC)
        issue = await session.get(Issue, download.issue_id)
        if issue and (not retry or issue.status in (IssueStatus.WANTED, IssueStatus.OWNED)):
            issue.status = IssueStatus.DOWNLOADING
        log.info("download_sent")

    async def grab_release(
        self,
        session: AsyncSession,
        issue_id: int,
        download_url: str,
        title: str,
        indexer_name: str,
        is_torrent: bool,
        file_size: int | None = None,
        indexer_id: int | None = None,
        *,
        replace_existing_file: bool = False,
    ) -> DownloadHistory:
        """Grab a specific release selected by the user.

        Constructs a ReleaseResult and delegates to send_to_client().
        """
        from pullbox.providers.base import ReleaseResult

        release = ReleaseResult(
            title=title,
            indexer_name=indexer_name,
            download_url=download_url,
            size_bytes=file_size,
            age_days=None,
            seeders=None,
            leechers=None,
            grabs=None,
            is_torrent=is_torrent,
            category=None,
            published_at=None,
            indexer_id=indexer_id,
        )
        return await self.send_to_client(
            session,
            release,
            issue_id,
            indexer_id=indexer_id,
            replace_existing_file=replace_existing_file,
        )

    async def check_active_downloads(
        self,
        session: AsyncSession,
        on_failure: Callable[[DownloadHistory, str | None], Awaitable[None]] | None = None,
    ) -> dict[str, int]:
        """Poll download clients for status updates on active downloads.

        Args:
            session: Database session.
            on_failure: Optional async callback invoked when a download fails.
                Receives the DownloadHistory and error message.  When provided,
                the callback is responsible for setting the download state.
                When ``None``, failures are marked FAILED and a DownloadFailed
                event is emitted immediately.

        Returns a summary of state transitions.
        """
        result = await session.execute(
            select(DownloadHistory).where(
                DownloadHistory.state.in_(
                    [
                        DownloadState.SENT,
                        DownloadState.DOWNLOADING,
                        DownloadState.FINALIZING,
                    ]
                )
            )
        )
        active = list(result.scalars().all())

        if not active:
            return {"checked": 0, "completed": 0, "failed": 0}

        completed = 0
        failed = 0

        for download in active:
            client = self.get_client_for_download(download)
            if not client:
                continue

            # If we don't have an external_id yet (e.g. add_torrent couldn't
            # detect the hash immediately), try to match by title.
            if not download.external_id:
                if hasattr(client, "find_torrent_by_title") and download.title:
                    try:
                        found_hash = await client.find_torrent_by_title(str(download.title))
                        if found_hash:
                            download.external_id = found_hash
                            logger.debug(
                                "download_matched_by_title",
                                download_id=download.id,
                                title=download.title,
                                external_id=found_hash,
                            )
                        else:
                            continue  # still not found, try next poll
                    except Exception:
                        logger.debug(
                            "download_title_match_failed",
                            download_id=download.id,
                        )
                        continue
                else:
                    continue

            try:
                status = await client.get_download_status(download.external_id)
            # noinspection PyBroadException
            except Exception:
                logger.exception(
                    "download_status_check_failed",
                    download_id=download.id,
                    external_id=download.external_id,
                )
                continue

            # Update state based on client status
            if status.state == "completed":
                download.state = DownloadState.COMPLETED
                download.completed_at = datetime.now(UTC)
                if status.downloaded_path:
                    download.downloaded_path = status.downloaded_path
                completed += 1

            elif status.state == "failed":
                failed += 1
                if on_failure:
                    await on_failure(download, status.error_message)
                else:
                    download.state = DownloadState.FAILED
                    download.error_message = status.error_message

            elif status.state == "downloading":
                download.state = DownloadState.DOWNLOADING
                if status.downloaded_path and not download.downloaded_path:
                    download.downloaded_path = status.downloaded_path

            elif status.state == "finalizing":
                download.state = DownloadState.FINALIZING
                if status.downloaded_path and not download.downloaded_path:
                    download.downloaded_path = status.downloaded_path

            elif status.state == "paused":
                download.state = DownloadState.PAUSED

        summary = {
            "checked": len(active),
            "completed": completed,
            "failed": failed,
        }
        logger.info("download_status_check_complete", **summary)
        return summary

    @staticmethod
    async def get_queue(session: AsyncSession) -> list[DownloadHistory]:
        """Get all active transfers, including pending retries."""
        result = await session.execute(
            select(DownloadHistory)
            .where(DownloadHistory.state.in_(DOWNLOAD_QUEUE_STATES))
            .order_by(DownloadHistory.created_at.desc(), DownloadHistory.id.desc())
        )
        return list(result.scalars().all())

    @staticmethod
    async def get_history(
        session: AsyncSession,
        limit: int = 50,
        offset: int = 0,
    ) -> list[DownloadHistory]:
        """Get download history rows that belong on the downloads page."""
        result = await session.execute(
            select(DownloadHistory)
            .where(download_history_clause())
            .order_by(DownloadHistory.updated_at.desc(), DownloadHistory.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(result.scalars().all())

    async def retry_download(
        self,
        session: AsyncSession,
        download_id: int,
    ) -> DownloadHistory:
        """Re-send a download to the download client (automated retry).

        Used by the retry scheduler when next_retry_at has elapsed.
        Preserves retry_count so backoff state is maintained.
        """
        return await self._retry(session, download_id, automatic=True)

    async def manual_retry(
        self,
        session: AsyncSession,
        download_id: int,
    ) -> DownloadHistory:
        """User-triggered retry that resets retry_count to 0."""
        return await self._retry(session, download_id, automatic=False)

    @staticmethod
    def _prepare_retry(download: DownloadHistory, *, automatic: bool) -> None:
        if not automatic:
            download.retry_count = 0
        download.state = DownloadState.QUEUED
        download.error_message = None
        download.external_id = None
        download.sent_at = None
        download.next_retry_at = None
        download.downloaded_path = None
        download.completed_at = None

    async def retry_once(
        self,
        session: AsyncSession,
        download: DownloadHistory,
        config: DownloadClientConfig,
        claim: Callable[[], Awaitable[None]],
    ) -> None:
        """Retry on the reviewed destination once, without scheduling any further attempts."""
        client = self.get_client_for_config(config.id, download.download_client)
        if client is None or config.id != download.download_client_config_id:
            raise ProviderError("download", "The reviewed client is unavailable.")
        await self._handoff(session, download, client, config, retry=True, claim_retry=claim)
        download.updated_at = datetime.now(UTC)
        await project_download_operation_progress(session, download)

    async def _retry(
        self,
        session: AsyncSession,
        download_id: int,
        *,
        automatic: bool,
    ) -> DownloadHistory:

        download = await session.get(DownloadHistory, download_id)
        if not download:
            raise NotFoundError("DownloadHistory", download_id)
        await check_submission_slot(session, download.issue_id)
        # Re-read after serializing: another worker can have claimed this scheduled retry.
        await session.refresh(download, with_for_update=True)
        if automatic and (
            download.max_retries == 0 or download.state != DownloadState.RETRY_PENDING
        ):
            raise ValidationError("This download is not scheduled for automatic retry.")
        if download.state not in (DownloadState.FAILED, DownloadState.RETRY_PENDING):
            raise ValidationError(f"Cannot retry download in state '{download.state}'")
        if not automatic:
            barrier = (await retry_barriers(session, [download])).get(download.issue_id)
            if barrier:
                raise ValidationError(f"{barrier}. Check the issue before retrying.")
        client = self.get_client_for_download(download)
        if not client or client.client_type != download.download_client.value:
            download.state = DownloadState.FAILED
            download.error_message = "No download client available"
        else:
            config = await self._persisted_config_for_client(session, client)
            if config is not None:
                download.download_client_config_id = config.id
            self._prepare_retry(download, automatic=automatic)
            await self._handoff(session, download, client, config, retry=True)
        await project_download_operation_progress(session, download)
        return download

    async def add_torrent_to_client(
        self,
        client: DownloadClient,
        *,
        url: str,
        title: str,
        indexer_id: int | None,
        download_id: int,
        reviewed: bool = False,
        expected_hashes: set[str] | None = None,
        before_send: Callable[[], Awaitable[None]] | None = None,
    ) -> str | None:
        """Fetch HTTP torrent metadata in Pullbox; only magnets go to clients as URLs."""
        if url.lower().startswith("magnet:?"):
            if expected_hashes is not None:
                expected_hashes.update(magnet_info_hashes(url))
            if before_send:
                await before_send()
            return await client.add_torrent(url, title)

        from pullbox.tasks.download_progress import (
            clear_download_progress,
            record_transient_download_stage,
        )

        async def on_attempt(event: object) -> None:
            attempt = getattr(event, "attempt", None)
            total = getattr(event, "total", None)
            resolver_name = getattr(event, "resolver_name", "Browser resolver")
            record_transient_download_stage(
                download_id,
                f"Trying {resolver_name} (resolver {attempt} of {total})",
            )
            logger.info(
                "download_torznab_resolver_attempt",
                title=title,
                resolver_name=resolver_name,
                attempt=attempt,
                total=total,
            )

        try:
            if not url.lower().startswith(("http://", "https://")):
                raise ProviderError(
                    "download", "The torrent source URL must use HTTP, HTTPS, or magnet."
                )
            indexer = self._registry.get_indexer(indexer_id) if indexer_id is not None else None
            if indexer is None:
                raise ProviderError(
                    "download",
                    "The originating torrent indexer is unavailable. "
                    "Run the search again before retrying.",
                )
            fetch_descriptor = getattr(indexer, "fetch_torrent_descriptor", None)
            if fetch_descriptor is None:
                raise ProviderError(
                    "download", "The originating indexer cannot retrieve torrent metadata."
                )
            record_transient_download_stage(download_id, "Resolving torrent descriptor")
            descriptor = await fetch_descriptor(url, on_attempt=on_attempt)
            if not descriptor.magnet_url and descriptor.content is None:
                raise ProviderError("download", "Torznab returned no torrent descriptor data")
            if expected_hashes is not None:
                expected_hashes.update(
                    magnet_info_hashes(descriptor.magnet_url)
                    if descriptor.magnet_url
                    else torrent_info_hashes(descriptor.content)
                )
        except Exception as exc:
            clear_download_progress(download_id)
            if reviewed:
                raise DownloadClientError("Torrent lookup failed", submission="source") from exc
            raise

        try:
            if before_send:
                await before_send()
            record_transient_download_stage(download_id, "Sending torrent to download client")
            if descriptor.magnet_url:
                external_id = await client.add_torrent(descriptor.magnet_url, title)
            else:
                external_id = await client.add_torrent_data(descriptor.content, title)
            record_transient_download_stage(download_id, "Waiting for download client")
            return external_id
        except Exception:
            clear_download_progress(download_id)
            raise

    def _select_client(self, protocol: AcquisitionProtocol) -> DownloadClient | None:
        """Select the highest-priority client for an acquisition protocol."""
        if protocol is AcquisitionProtocol.TORRENT:
            return self._registry.get_torrent_client()
        if protocol is AcquisitionProtocol.USENET:
            return self._registry.get_nzb_client()
        return None

    def _config_id_for_client(self, client: DownloadClient) -> int | None:
        """Return the persisted config ID registered for one client instance."""
        for config_id, registered_client in self._registry.get_download_client_items():
            if registered_client is client:
                return config_id
        return None

    async def _persisted_config_for_client(
        self,
        session: AsyncSession,
        client: DownloadClient,
    ) -> DownloadClientConfig | None:
        """Keep the original persisted destination for an uncertain submission."""
        config_id = self._config_id_for_client(client)
        if config_id is None:
            return None

        config = await session.get(DownloadClientConfig, config_id)
        if config is None:
            logger.warning(
                "download_client_config_not_persisted",
                client_config_id=config_id,
                client_type=client.client_type,
            )
            return None
        return config

    def get_client_for_download(self, download: DownloadHistory) -> DownloadClient | None:
        """Resolve the exact persisted client, with fallback for legacy null rows."""
        if download.download_client_config_id is not None:
            return self._registry.get_download_client(download.download_client_config_id)
        return self._registry.get_client_for_type(str(download.download_client))

    def get_client_for_config(self, config_id: int, client_type: object) -> DownloadClient | None:
        client = self._registry.get_download_client(config_id)
        return client if client and client.client_type == str(client_type) else None

    def get_client_for_type(self, client_type: object) -> DownloadClient | None:
        """Get the client for a given DownloadClientType value."""
        return self._registry.get_client_for_type(str(client_type))
