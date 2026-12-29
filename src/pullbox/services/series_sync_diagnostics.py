"""Small per-run summaries and immutable, actionable utility log events."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from pullbox.core.log_sanitizer import sanitize_log_string
from pullbox.core.metadata_identity import MetadataSource
from pullbox.schemas.metadata_sources import SourceStatus
from pullbox.schemas.series_metadata_links import LookupFailure  # noqa: TC001 - Pydantic checkpoint
from pullbox.services.gcd_edition_fallback import LOCAL_MISSES
from pullbox.services.series_metadata_links import SOURCE_LABELS
from pullbox.utilities.logging_config import persist_runtime_utility_log

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.schemas.metadata_sources import SourceOutcome
    from pullbox.schemas.series_metadata_links import ProviderMatch, SeriesSyncStatus


class SyncDiagnostics(BaseModel):
    trace: dict[str, str] = Field(default_factory=dict)
    retry_of: str | None = None
    retry_failures: list[LookupFailure] = Field(default_factory=list)
    providers: dict[str, dict[str, int]] = Field(default_factory=dict)
    catalog: dict[str, str] = Field(default_factory=dict)
    stop_phase: str | None = None
    error_type: str | None = None

    def count(self, label: str, outcome: str) -> None:
        counts = self.providers.setdefault(label, {})
        counts[outcome] = counts.get(outcome, 0) + 1

    def record_sources(self, outcomes: Iterable[SourceOutcome]) -> None:
        statuses = {item.source: item.status for item in outcomes}
        for source, status in statuses.items():
            if status not in {
                SourceStatus.DISABLED,
                SourceStatus.FEATURE_DISABLED,
                SourceStatus.NOT_QUERIED,
            }:
                self.count(SOURCE_LABELS[source], status.value)
        if (
            statuses.get(MetadataSource.GCD_LOCAL) in LOCAL_MISSES
            and statuses.get(MetadataSource.GCD_API_V2) == SourceStatus.OK
        ):
            self.count("GCD API", "local_fallback")

    def projection(self, state: SeriesSyncStatus) -> SeriesSyncStatus:
        # A retry retains unrelated reviews on Series Details, not in its own job history.
        if not self.retry_of:
            return state
        return state.model_copy(
            update={
                "matches": [],
                "notices": state.notices[-1:] if state.phase == "failed" else [],
                "failures": self.retry_failures,
                "review": len({item.issue_id for item in self.retry_failures}),
            }
        )


def clean(value: str) -> str:
    return sanitize_log_string(" ".join(value.split()))[:800]


def match_key(match: ProviderMatch) -> tuple[object, ...]:
    return (match.source, match.issue_id, match.external_id, match.linked_id, match.parent_id)


def log_refresh(
    db: AsyncSession,
    sid: int,
    state: SeriesSyncStatus,
    summary: SyncDiagnostics,
    previous: dict[str, Any],
    current: dict[str, Any],
    *,
    failed: int,
    outcome: str,
    previous_matches: set[tuple[object, ...]] | None,
) -> None:
    """Emit changes only; a warning does not turn subsequent stages into warnings."""
    phase = summary.stop_phase or state.phase
    if phase == "failed":
        phase = previous.get("phase", "catalog")

    def emit(level: str, message: str, code: str, **details: object) -> None:
        persist_runtime_utility_log(
            db,
            configured_level="INFO",
            job_id=state.run_id,
            level=level,
            message=clean(message),
            extra={
                "series_id": sid,
                "run_id": state.run_id,
                "outcome": outcome,
                "phase": phase,
                "event" if level == "INFO" else "error_code": code,
                **details,
            },
        )

    if not previous and summary.retry_of:
        emit("INFO", "Retrying previously failed lookups.", "retry", prior_run_id=summary.retry_of)

    if summary.catalog and summary.catalog != previous.get("catalog"):
        labels = ", ".join(f"{name}: {status}" for name, status in summary.catalog.items())
        emit(
            "INFO",
            f"Catalog results: {labels}.",
            "catalog_results",
            providers=summary.catalog,
            phase="catalog",
        )

    for index, match in enumerate(state.matches):
        if previous_matches is not None:
            if match_key(match) in previous_matches:
                continue
        elif index < previous.get("match_count", 0):
            continue
        provider = "LOCG" if match.source == "locg" else SOURCE_LABELS[match.source]
        candidate = f" ID {match.external_id}" if match.external_id else ""
        if match.linked_id:
            reason = f"Already linked to ID {match.linked_id}."
        elif match.source == "locg":
            reason = "The catalog did not provide enough evidence to confirm this issue."
        else:
            reason = "No shared issue ID was available."
        emit(
            "WARNING",
            f"#{match.number} · {provider}{candidate}: {reason} No link was changed.",
            "match_conflict" if match.linked_id else "unverified_match",
            phase="catalog",
            provider=provider,
            issue_id=match.issue_id,
            issue_number=match.number,
            external_id=match.external_id,
            linked_id=match.linked_id,
            parent_id=match.parent_id,
            action="matches",
            retryable=False,
        )

    for problem in state.failures[previous.get("failure_count", 0) :]:
        emit(
            "WARNING",
            f"#{problem.number} · {problem.provider}: {problem.message}",
            problem.code,
            phase="issues",
            provider=problem.provider,
            issue_id=problem.issue_id,
            issue_number=problem.number,
            external_id=problem.external_id,
            retryable=problem.retryable,
            action="retry" if problem.retryable else "issue",
        )

    end = len(state.notices) - int(state.phase == "failed")
    for notice in state.notices[previous.get("notice_count", 0) : max(0, end)]:
        emit(
            "WARNING",
            notice,
            "provider_notice",
            action="series",
            phase=previous.get("phase", phase),
        )

    if state.locg_access and state.locg_access != previous.get("locg_access"):
        emit(
            "WARNING",
            "LOCG access paused. Check Metadata settings before resuming.",
            f"locg_{state.locg_access}",
            provider="LOCG",
            action="settings",
        )
    if state.sidecar_counts and state.sidecar_counts != previous.get("sidecars"):
        counts = state.sidecar_counts
        blocked = counts.get("blocked", 0)
        emit(
            "WARNING" if blocked else "INFO",
            f"series.json: {counts.get('updated', 0)} updated, {counts.get('current', 0)} current, "
            f"{blocked} not written.",
            "sidecar_review" if blocked else "sidecar_sync",
            phase="sidecars",
            counts=counts,
            action="series",
        )

    if state.phase in {"finished", "failed", "cancelled"}:
        for label, counts in summary.providers.items():
            result = ", ".join(f"{n} {key.replace('_', ' ')}" for key, n in counts.items())
            emit(
                "INFO",
                f"{label}: {result}.",
                "provider_results",
                provider=label,
                counts=counts,
                phase="issues",
            )
        emit(
            "ERROR" if state.phase == "failed" else "INFO",
            current["status_message"],
            f"{phase}_stopped" if state.phase == "failed" else state.phase,
            action="series",
            checked=state.done,
            total=state.total,
            failed=failed,
            covers_queued=state.covers_queued,
            files_queued=state.files_queued,
            provider_matches=len(state.matches),
            error_type=summary.error_type,
        )
    elif any(
        previous.get(key) != current.get(key) for key in ("phase", "status_message", "resume_at")
    ):
        if state.paused and state.pause_error:
            emit("WARNING", state.pause_error, "provider_paused", action="settings")
        else:
            emit(
                "INFO",
                current["status_message"],
                "progress",
                provider=current["wait_provider"],
                resume_at=current["resume_at"],
            )
