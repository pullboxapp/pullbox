"""Operator guidance from bounded source outcomes, never from upstream error text."""

from pullbox.core.metadata_identity import MetadataSource
from pullbox.schemas.metadata_sources import SourceOutcome, SourceStatus

_ACCESS = {
    SourceStatus.DISABLED: "disabled in Metadata settings",
    SourceStatus.FEATURE_DISABLED: "disabled by a deployment setting; see Metadata settings",
    SourceStatus.NOT_IMPLEMENTED: "not available yet",
    SourceStatus.UNCONFIGURED: "needs credentials in Metadata settings",
    SourceStatus.INVALID_CONFIG: "check its configuration in Metadata settings",
    SourceStatus.AUTHENTICATION_FAILED: "credentials were rejected; check Metadata settings",
    SourceStatus.RATE_LIMITED: "rate limited; try again later",
    SourceStatus.TIMEOUT: "timed out; try again later",
    SourceStatus.UNAVAILABLE: "unavailable; check its status in Metadata settings",
    SourceStatus.INCOMPATIBLE_RESPONSE: "returned an unreadable response",
}

_LOCAL_SETUP = {
    MetadataSource.COMICVINE_LOCAL: "download the local catalog in Metadata settings",
    MetadataSource.GCD_LOCAL: "validate the GCD database path in Metadata settings",
}


def source_access_detail(outcome: SourceOutcome) -> str | None:
    source, status = outcome.source, outcome.status
    if status is SourceStatus.UNCONFIGURED:
        return _LOCAL_SETUP.get(source, _ACCESS[status])
    if source is MetadataSource.GCD_LOCAL and status is SourceStatus.INVALID_CONFIG:
        return _LOCAL_SETUP[source]
    if source is MetadataSource.GCD_LOCAL and status is SourceStatus.UNAVAILABLE:
        return "catalog unavailable; retry or check the mounted database path in Metadata settings"
    if outcome.retry_after_seconds and outcome.retry_after_seconds > 0:
        waiting = {
            SourceStatus.RATE_LIMITED: "requests paused",
            SourceStatus.TIMEOUT: "request timed out",
            SourceStatus.UNAVAILABLE: "temporarily unavailable",
        }.get(status)
        if waiting:
            seconds = outcome.retry_after_seconds
            return f"{waiting}; try again in {seconds} {'second' if seconds == 1 else 'seconds'}"
    return _ACCESS.get(status)
