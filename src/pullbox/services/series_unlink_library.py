"""Projection and database cleanup for a reviewed series unlink."""

import json
from dataclasses import dataclass

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityEvidenceKind,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Series
from pullbox.models.metadata_identity import SeriesExternalIdentity, SeriesIdentityEvent
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, MetadataValues
from pullbox.services.issue_unlink_library import (
    UnlinkBlockedError,
    _dependencies,
    _owned,
    _sources,
)
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_entity_values import apply_series_metadata_values
from pullbox.services.metadata_identity_review import reject_verified_link
from pullbox.services.metadata_series_refresh_state import RefreshEntityState, SeriesRefreshState

STALE_SERIES = "The series, provider matches or files changed. Close and preview the unlink again."


@dataclass(frozen=True)
class ParentProjection:
    snapshot: MetadataSnapshot
    cleared: tuple[str, ...]
    preserved: tuple[str, ...]


def parent_projection(
    member: RefreshEntityState, removed: tuple[ExternalIdentityRef, ...]
) -> ParentProjection:
    # Keep the library name and catalog structure even without a provider.
    keep = {"title", "sort_title", "issue_count", "status", "series_type"}
    prior = member.baseline
    origins = []
    cleared = set()
    preserved = set()
    values = member.values.model_dump()
    for origin in prior.origins if prior else ():
        field = origin.field
        release = origin.passive_release
        owned = _owned(origin, removed) or (
            release
            and any(
                r.namespace == IdentityNamespace.LOCG and r.external_id == release.locg_series_id
                for r in removed
            )
        )
        if not owned:
            if origin.publisher_brands and any(
                r.namespace == IdentityNamespace.COMICVINE for r in removed
            ):
                origin = origin.model_copy(update={"publisher_brands": ()})
            origins.append(origin)
        elif (
            field in keep
            or origin.user_override
            or field in member.overrides
            or (prior and getattr(prior.values, field) != values[field])
        ):
            preserved.add(field)
            origins.append(
                FieldOrigin(
                    field=field,
                    domain=origin.domain,
                    observed_at=origin.observed_at,
                    user_override=field not in keep
                    or origin.user_override
                    or field in member.overrides,
                )
            )
        elif values[field] is not None:
            values[field] = None
            cleared.add(field)
    if values.get("imprint") and not values.get("publisher") and "publisher" in cleared:
        raise UnlinkBlockedError(
            "The saved imprint requires a publisher. Review these series fields before unlinking."
        )
    remaining = tuple(r for r in member.identities if r not in removed)
    snapshot = MetadataSnapshot(
        entity_kind=MetadataEntityKind.SERIES,
        identities=remaining,
        primary_provider=prior.primary_provider
        if prior and any(r.namespace == prior.primary_provider for r in remaining)
        else None,
        observed_identities=tuple(
            r for r in prior.observed_identities if all(x.namespace != r.namespace for x in removed)
        )
        if prior
        else (),
        values=MetadataValues.model_validate(values),
        origins=tuple(origins),
    )
    return ParentProjection(snapshot, tuple(sorted(cleared)), tuple(sorted(preserved)))


async def removal_set(
    db: AsyncSession, state: SeriesRefreshState, selected: ExternalIdentityRef
) -> tuple[ExternalIdentityRef, ...]:
    if selected not in state.series.identities:
        raise UnlinkBlockedError(STALE_SERIES)
    if selected.namespace != IdentityNamespace.METRON:
        return (selected,)
    sid = state.series.local_id
    candidates = set()
    for row in await db.scalars(
        select(SeriesExternalIdentity).where(
            SeriesExternalIdentity.series_id == sid,
            SeriesExternalIdentity.evidence_kind == IdentityEvidenceKind.PROVIDER_CROSSWALK,
            SeriesExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
        )
    ):
        source = json.loads(row.evidence_locator or "{}").get("origin", {}).get("source_identity")
        if source != {
            "namespace": "metron",
            "entity_kind": "series",
            "external_id": selected.external_id,
        }:
            continue
        independent = await db.scalar(
            select(SeriesIdentityEvent.id)
            .where(
                SeriesIdentityEvent.series_id == sid,
                SeriesIdentityEvent.identity_namespace == row.identity_namespace,
                SeriesIdentityEvent.external_id == row.external_id,
                SeriesIdentityEvent.evidence_kind != IdentityEvidenceKind.PROVIDER_CROSSWALK,
                SeriesIdentityEvent.verification_state == IdentityVerificationState.VERIFIED,
            )
            .limit(1)
        )
        if not independent:
            candidates.add(row.identity_namespace)
    # An independently confirmed issue also needs its verified parent.
    for issue in state.issues:
        if not candidates:
            break
        if not any(r.namespace in candidates for r in issue.identities):
            continue
        metron = next(
            (r for r in issue.identities if r.namespace == IdentityNamespace.METRON), None
        )
        dependent = (
            await _dependencies(
                db, SeriesRefreshState(state.series, (issue,), state.policies), metron
            )
            if metron
            else ()
        )
        candidates.difference_update(r.namespace for r in issue.identities if r not in dependent)
    return (selected, *(r for r in state.series.identities if r.namespace in candidates))


async def apply_parent(
    db: AsyncSession,
    state: SeriesRefreshState,
    removed: tuple[ExternalIdentityRef, ...],
    after: MetadataSnapshot,
    actor: int,
    digest: str,
) -> None:
    sid = state.series.local_id
    series = await db.get(Series, sid)
    if not series:
        raise UnlinkBlockedError(STALE_SERIES)
    for ref in removed:
        await reject_verified_link(db, sid, ref, actor, digest)
        if series.metadata_source in _sources(ref):
            series.metadata_source = None
        await db.execute(
            delete(Entry)
            .where(
                Entry.provider_name.in_(_sources(ref)),
                Entry.cache_kind == "source-read-v1",
                Entry.request["operation"].as_string().in_(["series_details", "issue_list"]),
                Entry.request["external_id"].as_string() == ref.external_id,
            )
            .execution_options(synchronize_session=False)
        )
        if ref.namespace == IdentityNamespace.GCD:
            from pullbox.services.gcd_variants import forget_catalog

            await forget_catalog(db, ref.external_id)
        if ref.namespace == IdentityNamespace.COMICVINE:
            series.comicvine_url = None
            await db.execute(
                delete(Entry)
                .where(
                    Entry.provider_name == "comicvine",
                    Entry.cache_kind.in_(
                        ["get_series", "get_issues_for_series", "get_issues_for_series_by_number"]
                    ),
                    Entry.request["series_provider_id"].as_string() == ref.external_id,
                )
                .execution_options(synchronize_session=False)
            )
        if ref.namespace == IdentityNamespace.LOCG:
            await db.execute(
                delete(Entry).where(
                    Entry.provider_name == "locg",
                    Entry.cache_kind.in_(
                        ["locg-catalog-v1", "locg-detail-v1", "locg-missing-cover-v1"]
                    ),
                    Entry.cache_key.startswith(f"{ref.external_id}:"),
                )
            )
    series.catalog_exclusions = [
        e.model_dump(mode="json")
        for e in state.catalog_exclusions
        if not any(
            e.source.identity_namespace == ref.namespace and e.series_external_id == ref.external_id
            for ref in removed
        )
    ]
    await apply_series_metadata_values(db, series, after.values, before=state.series.values)
    await save_metadata_baselines(
        db, [MetadataBaselineWrite(sid, after, state.series.baseline_revision)], workflow="unlink"
    )
    await db.flush()
