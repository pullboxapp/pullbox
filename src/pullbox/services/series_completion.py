"""Review and fill a story arc's partial series without refreshing existing issues."""

import hashlib
import hmac
import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.series import IssueCatalogState
from pullbox.schemas.metadata_sources import SourceCapability, SourceOutcome
from pullbox.services.gcd_edition_fallback import LOCAL_MISSES
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_issue_catalog import apply_issue_batch
from pullbox.services.metadata_series_adoption import (
    SeriesAdoptionError,
    SourceIssueBatch,
    SourceSeriesBundle,
    _identities,
    _metadata_label,
    _require_unowned_issues,
    _series_owner,
    _validate_bundle,
    fetch_source_series_bundle,
)
from pullbox.services.metadata_series_refresh import _with_derived
from pullbox.services.metadata_series_refresh_state import (
    SeriesRefreshState,
    read_series_refresh_state,
)
from pullbox.services.metadata_source_notices import source_access_detail
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.series_metadata_links import SOURCE_LABELS


class CompletionError(ValueError):
    """Safe, actionable reasons for refusing to extend a partial series."""


_REMOTE = {
    MetadataSource.GCD_LOCAL: MetadataSource.GCD_API_V2,
    MetadataSource.COMICVINE_LOCAL: MetadataSource.COMICVINE_API,
}


def completion_sources(source: MetadataSource, *, preview: bool) -> tuple[MetadataSource, ...]:
    if preview and source in _REMOTE:
        return source, _REMOTE[source]
    return (source,)


async def completion_catalog(
    registry: MetadataSourceRegistry, source: MetadataSource, external_id: str, *, preview: bool
) -> SourceSeriesBundle:
    """Fallback only for unavailable local data, never after the operator picks a catalog."""
    sources = completion_sources(source, preview=preview)
    for candidate in sources:
        runtime = registry.runtime.get(candidate)
        if runtime is None:
            raise CompletionError(f"Check {SOURCE_LABELS[candidate]} in Metadata settings.")
        try:
            return await fetch_source_series_bundle(
                registry,
                candidate,
                external_id,
                source_revision=runtime.policy.revision,
                for_add=True,
            )
        except SeriesAdoptionError as exc:
            if exc.status is None:
                raise
            if (
                candidate != sources[-1]
                and exc.status in LOCAL_MISSES
                and all(
                    registry.source_availability(sources[-1], capability) is None
                    for capability in (SourceCapability.SERIES_DETAILS, SourceCapability.ISSUE_LIST)
                )
            ):
                continue
            reason = source_access_detail(
                SourceOutcome(
                    source=candidate, status=exc.status, retry_after_seconds=exc.retry_after_seconds
                )
            )
            raise CompletionError(
                f"{SOURCE_LABELS[candidate]}: {reason or 'catalog unavailable'}."
            ) from exc
    raise CompletionError("No catalog is available. Check Metadata settings.")


@dataclass(frozen=True)
class CompletionPreview:
    title: str
    source: MetadataSource
    source_label: str
    external_id: str
    existing: int
    additions: tuple[str, ...]
    token: str


def seed_source(state: IssueCatalogState, origin: str | None) -> MetadataSource | None:
    if state != IssueCatalogState.PARTIAL:
        return None
    if origin == "comicvine_partial":
        return MetadataSource.COMICVINE_API
    return next((src for src in MetadataSource if origin == f"{src.value}_partial"), None)


async def completion_target(
    session: AsyncSession, series_id: int, source: MetadataSource | None, external_id: str | None
) -> tuple[MetadataSource, str]:
    series = await session.get(Series, series_id, populate_existing=True)
    if not series or not (seed := seed_source(series.issue_catalog_state, series.metadata_source)):
        raise CompletionError("This series is no longer a partial series. Reload Series Details.")
    source = source or seed
    current = await session.scalar(
        select(SeriesExternalIdentity.external_id).where(
            SeriesExternalIdentity.series_id == series_id,
            SeriesExternalIdentity.identity_namespace == source.identity_namespace,
            SeriesExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
        )
    )
    if not current or (external_id is not None and current != external_id):
        raise CompletionError(
            "Review the verified series link under Metadata Sources before continuing."
        )
    return source, current


async def _plan(
    session: AsyncSession,
    series: Series,
    state: SeriesRefreshState,
    bundle: SourceSeriesBundle,
    actor_id: int,
) -> CompletionPreview:
    profile = bundle.series
    source = profile.source
    namespace = source.identity_namespace
    if not state.issues or state.catalog_exclusions or bundle.excluded_issues:
        raise CompletionError("This issue catalog needs review. Reload Series Details.")
    if not any(
        p.source == source and p.enabled and p.revision == bundle.source_revision
        for p in state.policies
    ):
        raise CompletionError("Provider settings changed. Review the catalog again.")
    numbers = _validate_bundle(bundle)
    parents = _identities(profile, MetadataEntityKind.SERIES)
    if not any(
        ref.namespace == namespace and ref.external_id == profile.external_id
        for ref in state.series.identities
    ):
        raise CompletionError("The series link changed. Review Metadata Sources.")
    # A crosswalk cannot redirect an existing series or replace a different verified ID.
    if any(a.namespace == b.namespace and a != b for a in parents for b in state.series.identities):
        raise CompletionError("Provider series IDs disagree. Review Metadata Sources.")
    if await _series_owner(session, parents, lock=False) is not series:
        raise CompletionError("The provider catalog belongs to a different series.")
    offered = {
        item.external_id: (item, text)
        for item, (_, text) in zip(bundle.issues, numbers, strict=True)
    }
    seen: set[str] = set()
    for local in state.issues:
        key = next(
            (ref.external_id for ref in local.identities if ref.namespace == namespace), None
        )
        number = local.values.issue_number_text
        if not key or key not in offered or key in seen or offered[key][1] != number:
            raise CompletionError(
                f"Issue #{number} does not have the same verified ID and number in this catalog. "
                "Open the issue and review its provider links."
            )
        if any(
            a.namespace == b.namespace and a != b
            for a in offered[key][0].cross_identities
            for b in local.identities
        ):
            raise CompletionError(f"Provider IDs disagree for issue #{number}. Review its links.")
        seen.add(key)
    missing = tuple(row for row in bundle.issues if row.external_id not in seen)
    await _require_unowned_issues(session, replace(bundle, issues=missing))
    previous = state.series.baseline
    if (
        previous
        and series.issue_count != len(offered)
        and any(item.field == "issue_count" and item.user_override for item in previous.origins)
    ):
        raise CompletionError(
            "The protected issue count differs from the catalog. Review the series metadata."
        )
    evidence = [
        actor_id,
        series.id,
        series.title,
        series.issue_count,
        series.metadata_source,
        series.monitored,
        state.series.claims,
        state.series.baseline_revision,
        [(row.local_id, row.values.issue_number_text, row.claims) for row in state.issues],
        source,
        bundle.source_revision,
        parents,
    ]
    digest = hashlib.sha256(json.dumps(evidence, sort_keys=True, default=str).encode())
    for row in bundle.issues:
        digest.update(row.model_dump_json().encode())
    return CompletionPreview(
        series.title,
        source,
        SOURCE_LABELS[source],
        profile.external_id,
        len(seen),
        tuple(offered[row.external_id][1] for row in missing),
        digest.hexdigest(),
    )


async def _review(
    session: AsyncSession, series_id: int, bundle: SourceSeriesBundle, actor_id: int
) -> tuple[Series, SeriesRefreshState, CompletionPreview]:
    series = await session.get(Series, series_id, populate_existing=True)
    if series is None or not seed_source(series.issue_catalog_state, series.metadata_source):
        raise CompletionError("This series is no longer partial. Reload Series Details.")
    state = await read_series_refresh_state(session, series_id)
    return series, state, await _plan(session, series, state, bundle, actor_id)


async def preview_completion(
    session: AsyncSession, series_id: int, bundle: SourceSeriesBundle, *, actor_id: int
) -> CompletionPreview:
    return (await _review(session, series_id, bundle, actor_id))[2]


async def apply_completion(
    session: AsyncSession, series_id: int, bundle: SourceSeriesBundle, *, actor_id: int, token: str
) -> CompletionPreview:
    # Same parent-first lock order as Refresh; callers fetch the catalog before any locks.
    async with metadata_write_scope(session):
        await session.execute(
            select(MetadataSourceConfig)
            .order_by(MetadataSourceConfig.source)
            .with_for_update(read=True)
        )
        await session.execute(select(Series.id).where(Series.id == series_id).with_for_update())
        await session.execute(
            select(Issue.id)
            .where(Issue.series_id == series_id)
            .order_by(Issue.id)
            .with_for_update()
        )
        series, state, plan = await _review(session, series_id, bundle, actor_id)
        if not hmac.compare_digest(plan.token, token):
            raise CompletionError("The catalog or library changed. Review the series again.")
        now = datetime.now(UTC)
        batch = SourceIssueBatch(
            plan.source,
            plan.external_id,
            bundle.issues,
            bundle.source_revision,
            tuple(bundle.series.cross_identities),
        )
        created = await apply_issue_batch(
            session,
            state,
            batch,
            now,
            complete=True,
            reconcile_crosswalks=True,
            complete_missing_only=True,
        )
        if len(created) != len(plan.additions):
            raise CompletionError("The issue matches changed. Review the series again.")
        series.issue_count = plan.existing + len(created)
        series.issue_catalog_state = IssueCatalogState.COMPLETE
        series.issue_catalog_last_checked_at = series.issue_catalog_last_synced_at = now
        series.issue_catalog_error = None
        series.metadata_source = _metadata_label(plan.source)
        baseline = state.series.baseline
        if baseline and baseline.values.issue_count != series.issue_count:
            updated = _with_derived(baseline, "issue_count", series.issue_count, now)
            await save_metadata_baselines(
                session,
                [MetadataBaselineWrite(series_id, updated, state.series.baseline_revision)],
                workflow="catalog",
            )
        return plan
