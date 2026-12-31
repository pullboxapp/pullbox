"""Project and persist an issue unlink without modifying the series or shared entities."""

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityEvidenceKind,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.metadata_proxy import locg_enabled
from pullbox.models import Issue
from pullbox.models.issue import IssueContent, IssueRating
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueIdentityEvent,
    IssueProviderObservation,
)
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.schemas.issue_unlink import UnlinkIntent
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, MetadataValues
from pullbox.schemas.metadata_sources import ProviderIssueRead
from pullbox.services import editor_observations
from pullbox.services.issue_reference_pages import with_reference_pages
from pullbox.services.metadata_assembly import assemble_metadata
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_cache_policy import DETAIL
from pullbox.services.metadata_credits import check_archive_credits, write_issue_credits
from pullbox.services.metadata_entity_values import apply_issue_metadata_values
from pullbox.services.metadata_identity_review import reject_verified_link
from pullbox.services.metadata_series_refresh_state import SeriesRefreshState
from pullbox.services.series_metadata_propagation_preview import stable_propagation_evidence


class UnlinkBlockedError(ValueError):
    """Only messages safe to show operators."""


STALE = "This issue, its provider links or its file changed. Close and preview the unlink again."


def _sources(ref: ExternalIdentityRef) -> list[str]:
    return [
        ref.namespace.value,
        *(s.value for s in MetadataSource if s.identity_namespace == ref.namespace),
    ]


async def _dependencies(
    db: AsyncSession, state: SeriesRefreshState, selected: ExternalIdentityRef
) -> tuple[ExternalIdentityRef, ...]:
    member = state.issues[0]
    if selected not in member.identities:
        raise UnlinkBlockedError(STALE)
    removed = [selected]
    if selected.namespace is not IdentityNamespace.METRON:
        return tuple(removed)
    for row in await db.scalars(
        select(IssueExternalIdentity)
        .where(
            IssueExternalIdentity.issue_id == member.local_id,
            IssueExternalIdentity.evidence_kind == IdentityEvidenceKind.PROVIDER_CROSSWALK,
            IssueExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
        )
        .order_by(IssueExternalIdentity.id)
    ):
        origin = json.loads(row.evidence_locator or "{}").get("origin", {})
        if origin.get("source_identity") != {
            "namespace": "metron",
            "entity_kind": "issue",
            "external_id": selected.external_id,
        }:
            continue
        independent = await db.scalar(
            select(IssueIdentityEvent.id)
            .where(
                IssueIdentityEvent.issue_id == member.local_id,
                IssueIdentityEvent.identity_namespace == row.identity_namespace,
                IssueIdentityEvent.external_id == row.external_id,
                IssueIdentityEvent.evidence_kind != IdentityEvidenceKind.PROVIDER_CROSSWALK,
                IssueIdentityEvent.verification_state == IdentityVerificationState.VERIFIED,
            )
            .limit(1)
        )
        if not independent:
            removed.append(
                ExternalIdentityRef(
                    row.identity_namespace, MetadataEntityKind.ISSUE, row.external_id
                )
            )
    return tuple(removed)


def _owned(origin: FieldOrigin, removed: tuple[ExternalIdentityRef, ...]) -> bool:
    if origin.passive_release:
        return origin.passive_release.issue_identity in removed
    source = origin.source or origin.copied_from
    return any(source in _sources(ref) for ref in removed)


def _number_matches(value: str, expected: str | None) -> bool:
    try:
        return normalize_issue_number_text(value) == expected
    except ValueError:
        return False


async def _fallback(
    db: AsyncSession, state: SeriesRefreshState, current: MetadataSnapshot, fields: set[str]
) -> MetadataSnapshot:
    if not fields or not current.identities:
        return current
    bindings = await editor_observations.issue_bindings(
        db, state.issues[0].local_id, state.series.local_id
    )
    retained = await editor_observations.retained(db, bindings, ProviderIssueRead)
    linked = {r.namespace: r.external_id for r in current.identities}
    parents = {r.namespace: r.external_id for r in state.series.identities}
    now = datetime.now(UTC)
    valid = [
        (checked, row)
        for source, record in retained.items()
        if record
        for checked, row in [record]
        if source == row.source
        and source.identity_namespace == row.identity_namespace
        and linked.get(row.identity_namespace) == row.external_id
        and parents.get(row.identity_namespace) == row.series_external_id
        and now - DETAIL < checked <= now
        and _number_matches(row.issue_number_text, current.values.issue_number_text)
        and all(
            r.entity_kind == MetadataEntityKind.ISSUE
            and linked.get(r.namespace, r.external_id) == r.external_id
            for r in row.cross_identities
        )
        and any(p.source == source and p.enabled for p in state.policies)
    ]
    if valid:
        current = _ranked_values(state, current, fields, valid)
    ns = IdentityNamespace.LOCG
    binding = bindings.get(ns)
    if not binding or ns not in linked or not locg_enabled():
        return current
    from pullbox.services.locg_issue_editor import _Facts
    from pullbox.services.locg_refresh import detail_values, supplement

    record = await db.scalar(
        select(IssueProviderObservation).where(
            IssueProviderObservation.identity_id == binding.id,
            IssueProviderObservation.parent_id == binding.parent_id,
            IssueProviderObservation.parent_revision == binding.parent_revision,
            IssueProviderObservation.identity_revision == binding.revision,
            IssueProviderObservation.source == "locg",
            IssueProviderObservation.checked_at > now - DETAIL,
            IssueProviderObservation.checked_at <= now,
        )
    )
    if record is None:
        return current
    try:
        facts = _Facts.model_validate(record.values_json)
    except ValueError:
        return current
    if (facts.issue_id, facts.parent_id, facts.number) != (
        linked[ns],
        parents.get(ns),
        current.values.issue_number_text,
    ):
        return current
    options = {k: v for k, v in detail_values(facts.detail).items() if k in fields}
    return supplement(current, options, record.checked_at, state.policies)


def _ranked_values(
    state: SeriesRefreshState,
    current: MetadataSnapshot,
    fields: set[str],
    valid: list[tuple[datetime, ProviderIssueRead]],
) -> MetadataSnapshot:
    assembled = assemble_metadata(
        MetadataEntityKind.ISSUE,
        current.identities,
        [row for _, row in valid],
        state.policies,
        now=max(t for t, _ in valid),
        fields=frozenset(fields),
        parent_identities=state.series.identities,
    )
    additions = tuple(
        o
        for o in assembled.origins
        if o.field in fields and o.managed_source and getattr(assembled.values, o.field) is not None
    )
    return current.model_copy(
        update={
            "origins": (*current.origins, *additions),
            "values": MetadataValues.model_validate(
                {
                    **current.values.model_dump(),
                    **{o.field: getattr(assembled.values, o.field) for o in additions},
                }
            ),
        }
    )


async def project_unlink(
    db: AsyncSession,
    state: SeriesRefreshState,
    selected: ExternalIdentityRef | None,
    actor_id: int,
    series_after: MetadataSnapshot | None = None,
) -> tuple[UnlinkIntent, MetadataSnapshot]:
    from pullbox.services.series_provider_sync import guard_issue_unlink

    member = state.issues[0]
    await guard_issue_unlink(db, state.series.local_id, member.local_id)
    if series_after is not None:
        from pullbox.services.series_unlink_library import parent_projection

        parents = tuple(r for r in state.series.identities if r not in series_after.identities)
        if not parents or parent_projection(state.series, parents).snapshot != series_after:
            raise UnlinkBlockedError(STALE)
        refs: list[ExternalIdentityRef] = []
        for ref in member.identities:
            if any(ref.namespace == parent.namespace for parent in parents):
                refs.extend(await _dependencies(db, state, ref))
        removed = tuple(dict.fromkeys(refs))
    elif selected is not None:
        removed = await _dependencies(db, state, selected)
    else:
        raise UnlinkBlockedError(STALE)
    if not removed:
        from pullbox.services.series_metadata_propagation_preview import canonical_snapshot

        return UnlinkIntent(
            actor_id=actor_id,
            removed=(),
            cleared=(),
            preserved=(),
            replaced=(),
            stories=(),
            series_after=series_after,
            evidence=hashlib.sha256(
                stable_propagation_evidence(state.series) + stable_propagation_evidence(member)
            ).hexdigest(),
        ), canonical_snapshot(member, MetadataEntityKind.ISSUE)
    remaining = tuple(r for r in member.identities if r not in removed)
    pages = tuple(
        p for p in member.provider_links if not any(r.namespace == p.namespace for r in removed)
    )
    values = member.values.model_dump()
    origins: list[FieldOrigin] = []
    clear: set[str] = set()
    protected: set[str] = set()
    previous = member.baseline
    if previous:
        for o in previous.origins:
            if not _owned(o, removed):
                if o.retained_cast and any(
                    o.retained_cast.source in _sources(ref) for ref in removed
                ):
                    o = o.model_copy(update={"retained_cast": None})
                if o.retained_world_source and any(
                    o.retained_world_source in _sources(ref) for ref in removed
                ):
                    o = o.model_copy(update={"retained_world_source": None, "resource_ids": ()})
                origins.append(o)
                continue
            key = o.field
            if (
                o.user_override
                or key in member.overrides
                or key == "issue_number_text"
                or getattr(member.values, key) != getattr(previous.values, key)
            ):
                protected.add(key)
                origins.append(
                    FieldOrigin(
                        field=key, domain=o.domain, user_override=True, observed_at=o.observed_at
                    )
                )
            elif values.get(key) is not None:
                values[key] = None
                clear.add(key)
    after = MetadataSnapshot(
        entity_kind=MetadataEntityKind.ISSUE,
        identities=remaining,
        values=MetadataValues.model_validate(values),
        origins=tuple(origins),
        primary_provider=previous.primary_provider
        if previous and any(ref.namespace == previous.primary_provider for ref in remaining)
        else None,
        observed_identities=tuple(
            r
            for r in previous.observed_identities
            if all(r.namespace != x.namespace for x in removed)
        )
        if previous
        else (),
        diagnostics=tuple(
            d
            for d in previous.diagnostics
            if d.startswith("archive:") and not any(f":{k}:" in d for k in clear)
        )
        if previous
        else (),
    )
    after = with_reference_pages(
        replace(member, provider_links=pages), await _fallback(db, state, after, clear)
    )
    replaced = {k for k in clear if getattr(after.values, k) is not None}
    if "credits" in clear:
        await check_archive_credits(
            db, member.local_id, member.values.credits, after.values.credits or ()
        )
    stories: list[int] = []
    for ref in removed:
        stories.extend(
            await db.scalars(
                select(IssueContent.id).where(
                    IssueContent.issue_id == member.local_id,
                    IssueContent.source.in_(_sources(ref)),
                    IssueContent.issue_external_id == ref.external_id,
                )
            )
        )
    evidence = hashlib.sha256(
        stable_propagation_evidence(state.series) + stable_propagation_evidence(member)
    ).hexdigest()
    intent = UnlinkIntent(
        actor_id=actor_id,
        series_after=series_after,
        removed=removed,
        cleared=tuple(sorted(clear - replaced)),
        replaced=tuple(sorted(replaced)),
        preserved=tuple(sorted(protected)),
        stories=tuple(sorted(stories)),
        evidence=evidence,
    )
    return intent, after


async def apply_unlink(
    db: AsyncSession, state: SeriesRefreshState, intent: UnlinkIntent, after: MetadataSnapshot
) -> None:
    from pullbox.services.series_provider_sync import guard_issue_unlink

    member = state.issues[0]
    iid = member.local_id
    issue = await db.get(Issue, iid)
    if (
        not issue
        or tuple(r for r in member.identities if r not in intent.removed) != after.identities
    ):
        raise UnlinkBlockedError(STALE)
    await guard_issue_unlink(db, state.series.local_id, iid, removed=intent.removed)
    if not intent.removed:
        return
    from pullbox.services import issue_subject_editor

    await issue_subject_editor.detach(
        db, state, {s for ref in intent.removed for s in _sources(ref)}
    )
    for ref in intent.removed:
        await reject_verified_link(db, iid, ref, intent.actor_id, intent.evidence)
        if issue.metadata_source in _sources(ref):
            issue.metadata_source = None
        # Saving a different score normally retains old observations for comparison.
        # An unlink must forget even a previously deselected rating from this source.
        await db.execute(
            delete(IssueRating).where(
                IssueRating.issue_id == iid, IssueRating.source.in_(_sources(ref))
            )
        )
        await db.execute(
            delete(Entry)
            .where(
                Entry.provider_name.in_(_sources(ref)),
                Entry.cache_kind == "source-read-v1",
                Entry.request["operation"].as_string() == "issue_details",
                Entry.request["external_id"].as_string() == ref.external_id,
            )
            .execution_options(synchronize_session=False)
        )
        if ref.namespace == IdentityNamespace.GCD:
            from pullbox.services.gcd_variants import forget_catalog

            for parent in state.series.identities:
                if parent.namespace == ref.namespace:
                    await forget_catalog(db, parent.external_id)
        if ref.namespace == IdentityNamespace.LOCG:
            if (edition := state.series.edition) and edition.external_id == ref.external_id:
                await db.execute(
                    delete(Entry).where(
                        Entry.provider_name == "locg",
                        Entry.cache_kind == "locg-detail-v1",
                        Entry.cache_key == f"{edition.parent_id}:{ref.external_id}",
                    )
                )
            for parent in state.series.identities:
                if parent.namespace == ref.namespace:
                    await db.execute(
                        delete(Entry).where(
                            Entry.provider_name == "locg",
                            Entry.cache_kind == "locg-detail-v1",
                            Entry.cache_key == f"{parent.external_id}:{ref.external_id}",
                        )
                    )
        if ref.namespace == IdentityNamespace.COMICVINE:
            await db.execute(
                delete(Entry)
                .where(
                    Entry.provider_name == "comicvine",
                    Entry.cache_kind == "get_issue",
                    Entry.request["issue_provider_id"].as_string() == ref.external_id,
                )
                .execution_options(synchronize_session=False)
            )
    if intent.stories:
        await db.execute(
            delete(IssueContent).where(
                IssueContent.issue_id == iid, IssueContent.id.in_(intent.stories)
            )
        )
    apply_issue_metadata_values(issue, after.values)
    if "credits" in (*intent.cleared, *intent.replaced):
        await write_issue_credits(db, {iid: after.values.credits or ()})
    await save_metadata_baselines(
        db, [MetadataBaselineWrite(iid, after, member.baseline_revision)], workflow="unlink"
    )
    await db.flush()
