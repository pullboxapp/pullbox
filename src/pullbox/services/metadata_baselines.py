"""Durable canonical metadata baselines with caller-owned transactions."""

from collections.abc import Sequence
from dataclasses import dataclass

import structlog
from pydantic import ValidationError
from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.featured_names import APPEARANCE_FIELDS
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.operation_logging import trace_fields
from pullbox.models import Base, Issue, Series, StoryArc, StoryArcExternalIdentity
from pullbox.models.issue import IssueCoverBrand, IssueSeriesGroup
from pullbox.models.metadata_baseline import (
    IssueMetadataBaseline,
    SeriesMetadataBaseline,
    StoryArcMetadataBaseline,
)
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.services import subject_registry
from pullbox.services.metadata_editions import accepted_edition, write_editions
from pullbox.services.metadata_imprints import accepted_imprint, write_imprints
from pullbox.services.metadata_issue_appearances import (
    AppearanceLists,
    accepted_appearances,
    write_appearances,
)
from pullbox.services.metadata_issue_arc_references import (
    ArcReferences,
    accepted_arc_references,
    write_arc_references,
)
from pullbox.services.metadata_issue_labels import (
    LABEL_FIELDS,
    SERIES_LABEL_FIELDS,
    TITLE_FIELDS,
    accepted_labels,
    write_labels,
    write_title_entries,
)
from pullbox.services.metadata_issue_ratings import SavedRating, accepted_rating, write_ratings
from pullbox.services.metadata_issue_references import (
    References,
    accepted_references,
    write_references,
)
from pullbox.services.metadata_issue_universes import (
    UniversePairs,
    accepted_universes,
    write_universes,
)
from pullbox.services.metadata_journal import Change, Workflow, field_changes, record_changes
from pullbox.services.metadata_writer_identity import metadata_write_scope

_MODELS: dict[
    MetadataEntityKind,
    tuple[
        type[Series] | type[Issue] | type[StoryArc],
        type[SeriesMetadataBaseline] | type[IssueMetadataBaseline] | type[StoryArcMetadataBaseline],
        type[SeriesExternalIdentity] | type[IssueExternalIdentity] | type[StoryArcExternalIdentity],
    ],
] = {
    MetadataEntityKind.SERIES: (Series, SeriesMetadataBaseline, SeriesExternalIdentity),
    MetadataEntityKind.ISSUE: (Issue, IssueMetadataBaseline, IssueExternalIdentity),
    MetadataEntityKind.STORY_ARC: (StoryArc, StoryArcMetadataBaseline, StoryArcExternalIdentity),
}


class MetadataBaselineConflictError(ValueError):
    """The baseline or its identity ownership changed before persistence."""


@dataclass(frozen=True)
class MetadataBaselineWrite:
    local_id: int
    snapshot: MetadataSnapshot
    expected_revision: int = 0
    offers: dict[str, dict[str, int]] | None = None


@dataclass(frozen=True)
class SavedMetadataBaseline:
    local_id: int
    revision: int
    snapshot: MetadataSnapshot


async def load_metadata_baseline(
    session: AsyncSession, kind: MetadataEntityKind, local_id: int
) -> SavedMetadataBaseline | None:
    return (await load_metadata_baselines(session, kind, {local_id})).get(local_id)


async def load_metadata_baselines(
    session: AsyncSession, kind: MetadataEntityKind, local_ids: set[int]
) -> dict[int, SavedMetadataBaseline]:
    """Read one bounded batch with the same validation as a detail lookup."""
    if not local_ids:
        return {}
    _, model, _ = _MODELS[kind]
    table = Base.metadata.tables[model.__tablename__]
    key = table.c[f"{kind.value}_id"]
    rows = await session.execute(
        select(key, table.c.revision, table.c.snapshot_json).where(key.in_(local_ids))
    )
    result = {}
    try:
        for local_id, revision, payload in rows:
            snapshot = MetadataSnapshot.model_validate_json(payload)
            if snapshot.entity_kind is not kind:
                raise ValueError("Wrong entity kind")
            result[local_id] = SavedMetadataBaseline(local_id, revision, snapshot)
    except (ValueError, ValidationError) as exc:
        raise MetadataBaselineConflictError(
            "Stored metadata baseline is invalid. Review before refreshing."
        ) from exc
    return result


async def save_metadata_baselines(
    session: AsyncSession,
    writes: Sequence[MetadataBaselineWrite],
    *,
    workflow: Workflow = "baseline",
) -> tuple[SavedMetadataBaseline, ...]:
    if not writes:
        return ()
    if len(writes) > 200:
        raise ValueError("Metadata baseline batches are limited to 200 entities")
    keys = set()
    payloads = []
    for item in writes:
        key = (item.snapshot.entity_kind, item.local_id)
        if (
            type(item.local_id) is not int
            or item.local_id <= 0
            or type(item.expected_revision) is not int
            or item.expected_revision < 0
            or key in keys
        ):
            raise ValueError("Invalid or repeated metadata baseline target")
        keys.add(key)
        payload = item.snapshot.model_dump_json()
        MetadataSnapshot.model_validate_json(payload)
        if len(payload.encode("utf-8")) > 1048576:
            raise ValueError("Metadata baseline exceeds its storage limit")
        payloads.append(payload)
    try:
        async with metadata_write_scope(session):
            await _lock_targets(session, writes)
            results = []
            changes: list[Change] = []
            for kind in (
                MetadataEntityKind.STORY_ARC,
                MetadataEntityKind.SERIES,
                MetadataEntityKind.ISSUE,
            ):
                group = [
                    (item, payload)
                    for item, payload in zip(writes, payloads, strict=True)
                    if item.snapshot.entity_kind is kind
                ]
                if group:
                    results.extend(await _save_group(session, kind, group, changes, workflow))
            await record_changes(session, workflow, changes)
            await session.flush()
    except IntegrityError as exc:
        raise MetadataBaselineConflictError(
            "Metadata baseline changed. Reload before retrying."
        ) from exc
    by_key = {(result.snapshot.entity_kind, result.local_id): result for result in results}
    return tuple(by_key[(item.snapshot.entity_kind, item.local_id)] for item in writes)


async def _issue_parents(session: AsyncSession, issue_ids: set[int]) -> dict[int, int]:
    if not issue_ids:
        return {}
    rows = await session.execute(select(Issue.id, Issue.series_id).where(Issue.id.in_(issue_ids)))
    return dict(rows.tuples().all())


async def _lock_targets(session: AsyncSession, writes: Sequence[MetadataBaselineWrite]) -> None:
    ids = {
        kind: {item.local_id for item in writes if item.snapshot.entity_kind is kind}
        for kind in MetadataEntityKind
    }
    issue_ids = ids[MetadataEntityKind.ISSUE]
    parents = await _issue_parents(session, issue_ids)
    series_ids = ids[MetadataEntityKind.SERIES] | set(parents.values())
    # Match identity writers: arcs, series parents, then issues, each in ID order.
    for kind, targets in (
        (MetadataEntityKind.STORY_ARC, ids[MetadataEntityKind.STORY_ARC]),
        (MetadataEntityKind.SERIES, series_ids),
        (MetadataEntityKind.ISSUE, issue_ids),
    ):
        if not targets:
            continue
        model, _, _ = _MODELS[kind]
        found = set(
            await session.scalars(
                select(model.id).where(model.id.in_(targets)).order_by(model.id).with_for_update()
            )
        )
        if found != targets:
            raise MetadataBaselineConflictError("Metadata target no longer exists.")
    if await _issue_parents(session, issue_ids) != parents:
        raise MetadataBaselineConflictError("Issue parent changed. Reload before retrying.")
    release_proofs = [
        (parents[item.local_id], origin.passive_release.locg_series_id)
        for item in writes
        if item.snapshot.entity_kind is MetadataEntityKind.ISSUE
        for origin in item.snapshot.origins
        if origin.passive_release is not None
    ]
    if release_proofs:
        verified_parents = set(
            (
                await session.execute(
                    select(SeriesExternalIdentity.series_id, SeriesExternalIdentity.external_id)
                    .where(
                        SeriesExternalIdentity.series_id.in_(
                            {parent for parent, _ in release_proofs}
                        ),
                        SeriesExternalIdentity.identity_namespace == IdentityNamespace.LOCG,
                        SeriesExternalIdentity.verification_state
                        == IdentityVerificationState.VERIFIED,
                    )
                    .with_for_update(read=True)
                )
            )
            .tuples()
            .all()
        )
        if any(proof not in verified_parents for proof in release_proofs):
            raise MetadataBaselineConflictError(
                "The series release link changed. Review the confirmed LOCG link before retrying."
            )


def accepted_series_groups(snapshot: MetadataSnapshot) -> tuple[str, ...] | None:
    if snapshot.values.series_groups and any(
        origin.field == "series_groups" and (origin.user_override or origin.provider_managed)
        for origin in snapshot.origins
    ):
        return snapshot.values.series_groups
    return None


async def _write_issue_labels(
    session: AsyncSession,
    model: type[IssueCoverBrand] | type[IssueSeriesGroup],
    changes: dict[int, tuple[str, ...]],
) -> None:
    if not changes:
        return
    await session.execute(delete(model).where(model.issue_id.in_(list(changes))))
    labels = [
        {"issue_id": issue_id, "position": position, "name": name}
        for issue_id, names in changes.items()
        for position, name in enumerate(names)
    ]
    if labels:
        await session.execute(insert(model), labels)


async def verified_baseline_identities(
    session: AsyncSession, kind: MetadataEntityKind, ids: Sequence[int], *, lock: bool = False
) -> dict[int, set[ExternalIdentityRef]]:
    """Use the same identity boundary in a read-only preview and again at publication."""
    claims = Base.metadata.tables[_MODELS[kind][2].__tablename__]
    key = f"{kind.value}_id"
    query = select(claims).where(claims.c[key].in_(ids))
    if lock:
        query = query.with_for_update(read=True)
    verified: dict[int, set[ExternalIdentityRef]] = {local_id: set() for local_id in ids}
    for claim in (await session.execute(query)).mappings():
        namespace = (
            claim.source if kind is MetadataEntityKind.STORY_ARC else claim.identity_namespace
        )
        if kind is MetadataEntityKind.STORY_ARC and (
            claim.namespace != "story_arc" or namespace not in IdentityNamespace
        ):
            continue
        if claim.verification_state == IdentityVerificationState.VERIFIED:
            verified[claim[key]].add(
                ExternalIdentityRef(IdentityNamespace(namespace), kind, claim.external_id)
            )
    return verified


async def _save_group(
    session: AsyncSession,
    kind: MetadataEntityKind,
    group: list[tuple[MetadataBaselineWrite, str]],
    changes: list[Change],
    workflow: Workflow,
) -> list[SavedMetadataBaseline]:
    _, model, _ = _MODELS[kind]
    table = Base.metadata.tables[model.__tablename__]
    key = f"{kind.value}_id"
    ids = [item.local_id for item, _ in group]
    saved = {
        row[key]: row
        for row in (
            await session.execute(select(table).where(table.c[key].in_(ids)).with_for_update())
        ).mappings()
    }
    verified = await verified_baseline_identities(session, kind, ids, lock=True)
    additions = []
    results = []
    edition_changes = {}
    brand_changes: dict[int, tuple[str, ...]] = {}
    group_changes: dict[int, tuple[str, ...]] = {}
    label_changes: dict[tuple[int, str], tuple[str, ...]] = {}
    title_changes: dict[tuple[int, str], tuple[str, ...]] = {}
    rating_changes: dict[int, SavedRating | None] = {}
    appearance_changes: AppearanceLists = {}
    universe_changes: dict[int, UniversePairs] = {}
    native_worlds: set[tuple[int, int]] = set()
    worlds: dict[tuple[int, int], tuple[str, str]] = {}
    arc_changes: dict[int, ArcReferences] = {}
    reference_changes: dict[int, References] = {}
    imprint_changes: dict[int, str | None] = {}
    for item, payload in group:
        row = saved.get(item.local_id)
        revision = row.revision if row else 0
        if (
            revision != item.expected_revision
            or set(item.snapshot.identities) != verified[item.local_id]
        ):
            structlog.get_logger(__name__).warning(
                "metadata_baseline_conflict",
                **trace_fields(),
                **{key: item.local_id},
                workflow=workflow,
                outcome="failed",
                expected=item.expected_revision,
                actual=revision,
                error_code="revision_changed"
                if revision != item.expected_revision
                else "identity_changed",
            )
            raise MetadataBaselineConflictError(
                "Metadata baseline or verified identities changed. Reload before retrying."
            )
        previous = MetadataSnapshot.model_validate_json(row.snapshot_json) if row else None
        changes.append(
            Change(
                kind,
                item.local_id,
                field_changes(previous, item.snapshot, item.offers, workflow=workflow),
                item.expected_revision + 1,
            )
        )
        if kind is MetadataEntityKind.SERIES:
            for field in SERIES_LABEL_FIELDS:
                names = accepted_labels(item.snapshot, field)
                if names != accepted_labels(previous, field):
                    label_changes[item.local_id, field] = names
        if kind is MetadataEntityKind.ISSUE:
            new = accepted_edition(item.snapshot)
            old = {}
            previous_brands = None
            previous_groups = None
            previous_imprint = None
            if previous:
                old = accepted_edition(previous)
                previous_brands = previous.values.cover_brands
                previous_groups = accepted_series_groups(previous)
                previous_imprint = accepted_imprint(previous)
            imprint = accepted_imprint(item.snapshot)
            if previous_imprint != imprint:
                imprint_changes[item.local_id] = imprint
            if previous_brands != item.snapshot.values.cover_brands:
                brand_changes[item.local_id] = item.snapshot.values.cover_brands or ()
            groups = accepted_series_groups(item.snapshot)
            if previous_groups != groups:
                group_changes[item.local_id] = groups or ()
            for field in LABEL_FIELDS:
                names = accepted_labels(item.snapshot, field)
                if names != accepted_labels(previous, field):
                    label_changes[item.local_id, field] = names
            for field in TITLE_FIELDS:
                titles = accepted_labels(item.snapshot, field)
                if titles != accepted_labels(previous, field):
                    title_changes[item.local_id, field] = titles
            rating = accepted_rating(item.snapshot)
            if rating != accepted_rating(previous):
                rating_changes[item.local_id] = rating
            before = accepted_appearances(previous)
            after = accepted_appearances(item.snapshot)
            for field in APPEARANCE_FIELDS:
                if before.get(field) != after.get(field):
                    appearance_changes[item.local_id, field] = after.get(field, [])
            universes = accepted_universes(item.snapshot)
            refs = subject_registry.world_refs(item.snapshot)
            if universes != accepted_universes(previous) or refs != subject_registry.world_refs(
                previous
            ):
                universe_changes[item.local_id] = universes
                native_worlds.update(
                    (item.local_id, p) for p in subject_registry.world_refs(previous)
                )
                worlds.update({(item.local_id, p): ref for p, ref in refs.items()})
            arcs = accepted_arc_references(item.snapshot)
            if arcs != accepted_arc_references(previous):
                arc_changes[item.local_id] = arcs
            references = accepted_references(item.snapshot)
            if references != accepted_references(previous):
                reference_changes[item.local_id] = references
            if old != new:
                edition_changes[item.local_id] = old, new
        values = {
            key: item.local_id,
            "revision": item.expected_revision + 1,
            "snapshot_json": payload,
        }
        if row is None:
            additions.append(values)
        else:
            await session.execute(
                update(table)
                .where(table.c.id == row.id, table.c.revision == item.expected_revision)
                .values(**values)
            )
        results.append(
            SavedMetadataBaseline(item.local_id, item.expected_revision + 1, item.snapshot)
        )
    if additions:
        await session.execute(insert(table), additions)
    await write_editions(session, edition_changes)
    await write_imprints(session, imprint_changes)
    await _write_issue_labels(session, IssueCoverBrand, brand_changes)
    await _write_issue_labels(session, IssueSeriesGroup, group_changes)
    await write_labels(session, label_changes, series=kind is MetadataEntityKind.SERIES)
    await write_title_entries(session, title_changes)
    await write_ratings(session, rating_changes)
    subjects = set(universe_changes) | {
        i for i, k in appearance_changes if k in ("teams", "locations")
    }
    retained = await subject_registry.local_subjects(session, subjects, native_worlds)
    await write_appearances(session, appearance_changes)
    await write_universes(session, universe_changes)
    await subject_registry.index_issues(session, subjects, retained, worlds)
    await write_arc_references(session, arc_changes)
    await write_references(session, reference_changes)
    return results
