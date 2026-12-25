"""Classify provider scheduling deadlines independently from failed requests."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pullbox.core.metadata_identity import MetadataSource
from pullbox.schemas.metadata_sources import SourceStatus
from pullbox.services.series_metadata_links import SOURCE_LABELS

if TYPE_CHECKING:
    from pullbox.providers.metadata.locg import LocgPausedError
    from pullbox.schemas.metadata_sources import SourceOutcome


class ProviderWaitError(Exception):
    """A scheduling deadline is not by itself evidence of a failed request."""

    def __init__(
        self,
        seconds: float,
        provider: str = "Provider",
        *,
        reason: str = "rate limit",
        outage: bool = False,
    ) -> None:
        self.seconds = seconds
        self.provider = provider
        self.reason = reason
        self.outage = outage

    @classmethod
    def from_source(cls, outcome: SourceOutcome) -> ProviderWaitError | None:
        label = SOURCE_LABELS[outcome.source]
        if outcome.status is SourceStatus.RATE_LIMITED:
            return cls(outcome.retry_after_seconds or 60, label)
        if outcome.status in {SourceStatus.TIMEOUT, SourceStatus.UNAVAILABLE} and (
            outcome.retry_after_seconds
            or (
                outcome.status is SourceStatus.UNAVAILABLE
                and outcome.source not in {MetadataSource.GCD_LOCAL, MetadataSource.COMICVINE_LOCAL}
            )
        ):
            reason = (
                "request timeout" if outcome.status is SourceStatus.TIMEOUT else "temporary outage"
            )
            return cls(outcome.retry_after_seconds or 60, label, reason=reason, outage=True)
        return None

    @classmethod
    def from_locg(cls, wait: LocgPausedError) -> ProviderWaitError:
        if wait.priority:
            return cls(wait.seconds, "LOCG", reason="interactive request")
        if wait.hourly:
            return cls(wait.seconds, "LOCG", reason="hourly request limit")
        if wait.status == 429:
            return cls(wait.seconds, "LOCG", reason="rate limit (HTTP 429)")
        if wait.status:
            return cls(
                wait.seconds, "LOCG", reason=f"temporary outage (HTTP {wait.status})", outage=True
            )
        return cls(wait.seconds, "LOCG", reason="request cooldown")

    def delay(self, failures: int) -> float:
        return max(self.seconds, 60 * 2 ** min(failures, 3) if self.outage else 1)
