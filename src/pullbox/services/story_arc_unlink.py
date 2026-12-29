"""Preview and detach one verified Story Arc source without changing the reading list."""

import hashlib
import hmac
import json
from dataclasses import dataclass

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import ExternalIdentityRef, IdentityNamespace
from pullbox.models import StoryArc
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.models.story_arc import IssueStoryArc, StoryArcLifecycle, StoryArcSourceKind
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, MetadataValues
from pullbox.services.cover_cache_service import review_arc_cover_cache
from pullbox.services.issue_unlink_library import UnlinkBlockedError, _owned, _sources
from pullbox.services.metadata_arc_baselines import PUBLICATION_FIELDS
from pullbox.services.metadata_arc_commands import saved_arc_source
from pullbox.services.metadata_arc_refresh import ARC_FIELDS, read_arc_refresh_state
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_identity_review import reject_verified_link
from pullbox.services.metadata_series_refresh_state import RefreshEntityState
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.series_metadata_propagation_preview import stable_propagation_evidence
from pullbox.services.story_arc_catalog_placement import has_initial_work
from pullbox.services.story_arc_linked_sources import KIND

CHANGED = "The Story Arc or provider link changed. Close this review and try again."


@dataclass(frozen=True)
class ArcUnlinkReview:
    name: str
    chapters: int
    detaches_catalog: bool
    remaining: tuple[ExternalIdentityRef, ...]
    cleared: tuple[str, ...]
    fingerprint: str
    baseline: MetadataSnapshot | None
    artwork: tuple[tuple[str, int, int, int, int], ...]


def _without_source(
    entity: RefreshEntityState, selected: ExternalIdentityRef
) -> tuple[MetadataSnapshot | None, tuple[str, ...]]:
    saved = entity.baseline
    if not saved:
        return None, ()
    fields = entity.values.model_dump()
    cleared = []
    origins = []
    for origin in saved.origins:
        if not _owned(origin, (selected,)):
            origins.append(origin)
            continue
        key = origin.field
        if key not in ARC_FIELDS and key not in PUBLICATION_FIELDS:
            raise ValueError(CHANGED)
        # The local name is required and may identify managed folders. Neither
        # it nor protected or independently edited values belong to the link.
        changed = fields.get(key) != getattr(saved.values, key)
        if key == "title" or origin.user_override or changed:
            origins.append(
                FieldOrigin(
                    field=key,
                    domain=origin.domain,
                    observed_at=origin.observed_at,
                    user_override=origin.user_override or changed,
                )
            )
        elif fields.get(key) is not None:
            fields[key] = None
            cleared.append(key)
    if (
        fields.get("year_first_published") is None
        and fields.get("year_first_published_uncertain") is not None
    ):
        raise ValueError(CHANGED)
    # The compatibility-only Comic Vine key is not a canonical baseline claim.
    identities = tuple(
        ref
        for ref, _, revision in entity.claims
        if revision and ref != selected and ref in entity.identities
    )
    return MetadataSnapshot(
        entity_kind=KIND,
        identities=identities,
        values=MetadataValues.model_validate(fields),
        origins=tuple(origins),
        observed_identities=tuple(
            ref for ref in saved.observed_identities if ref.namespace != selected.namespace
        ),
        primary_provider=saved.primary_provider
        if saved.primary_provider != selected.namespace
        else None,
    ), tuple(sorted(cleared))


async def _review(
    db: AsyncSession, arc: StoryArc, selected: ExternalIdentityRef, actor_id: int, *, lock: bool
) -> tuple[ArcUnlinkReview, int, list[IssueStoryArc]]:
    state = await read_arc_refresh_state(db, arc.id)
    entity = state.entity
    if (
        arc.lifecycle is not StoryArcLifecycle.ACTIVE
        or selected not in entity.identities
        or (
            selected.namespace is IdentityNamespace.COMICVINE
            and arc.comicvine_id
            and str(arc.comicvine_id) != selected.external_id
        )
    ):
        raise ValueError(CHANGED)
    if has_initial_work(arc):
        raise UnlinkBlockedError(
            "Finish or retry the initial Story Arc file copies before unlinking a provider."
        )
    origin = saved_arc_source(arc)
    remaining = tuple(ref for ref in entity.identities if ref != selected)
    if origin:
        detaches = origin.source.identity_namespace == selected.namespace
        if detaches and origin.external_id != selected.external_id:
            raise ValueError(CHANGED)
    else:
        detaches = not arc.diagnostics.get("catalog_detached") and (
            not remaining or selected.namespace is IdentityNamespace.COMICVINE
        )
    query = (
        select(IssueStoryArc)
        .where(IssueStoryArc.story_arc_id == arc.id)
        .order_by(IssueStoryArc.id)
        .execution_options(populate_existing=True)
    )
    members = list(await db.scalars(query.with_for_update() if lock else query))
    baseline, cleared = _without_source(entity, selected)
    artwork = await review_arc_cover_cache(db, arc.id) if "image_url" in cleared else ()
    proof = hashlib.sha256(stable_propagation_evidence(entity))
    proof.update(
        json.dumps(
            [
                actor_id,
                arc.id,
                selected.namespace.value,
                selected.external_id,
                arc.revision,
                arc.diagnostics,
                arc.comicvine_url,
                arc.cover_path,
                artwork,
                arc.publisher_id,
                [
                    [getattr(row, col.key) for col in IssueStoryArc.__table__.columns]
                    for row in members
                ],
            ],
            sort_keys=True,
            default=str,
        ).encode()
    )
    return (
        ArcUnlinkReview(
            arc.name,
            len(members),
            detaches,
            remaining,
            cleared,
            proof.hexdigest(),
            baseline,
            artwork,
        ),
        entity.baseline_revision,
        members,
    )


async def preview_arc_unlink(
    db: AsyncSession, arc: StoryArc, selected: ExternalIdentityRef, actor_id: int
) -> ArcUnlinkReview:
    review, _, _ = await _review(db, arc, selected, actor_id, lock=False)
    return review


def _detach_chapters(rows: list[IssueStoryArc], selected: ExternalIdentityRef) -> None:
    for row in rows:
        if (
            row.source_kind is not StoryArcSourceKind.PROVIDER
            or row.evidence.get("provider", "comicvine") != selected.namespace.value
            or row.source_arc_id not in {None, selected.external_id}
        ):
            continue
        row.source_kind = StoryArcSourceKind.PULLBOX
        row.source_arc_id = row.source_entry_id = row.source_issue_id = row.source_series_id = None
        row.evidence = {
            key: value
            for key, value in row.evidence.items()
            if key
            not in {"provider", "snapshot_fingerprint", "order_basis", "provider_response_ordinal"}
        }
        if row.resolution_method == f"exact_{selected.namespace.value}_id":
            row.resolution_method = None
            row.resolution_confidence = None


async def unlink_arc_provider(
    db: AsyncSession, arc_id: int, selected: ExternalIdentityRef, actor_id: int, fingerprint: str
) -> None:
    async with metadata_write_scope(db):
        arc = await db.get(StoryArc, arc_id, with_for_update=True, populate_existing=True)
        if arc is None:
            raise ValueError(CHANGED)
        review, revision, rows = await _review(db, arc, selected, actor_id, lock=True)
        if not hmac.compare_digest(review.fingerprint, fingerprint):
            raise ValueError(CHANGED)
        await reject_verified_link(db, arc_id, selected, actor_id, fingerprint)
        if selected.namespace is IdentityNamespace.COMICVINE:
            arc.comicvine_id = None
            arc.comicvine_url = None
        for key in review.cleared:
            if key == "image_url":
                arc.cover_url = arc.cover_path = None
            elif key == "publisher":
                arc.publisher_id = None
            else:
                setattr(arc, key, None)
        diagnostics = dict(arc.diagnostics)
        error = diagnostics.get("provider_refresh_error")
        if review.detaches_catalog:
            diagnostics.pop("provider_catalog", None)
            diagnostics["catalog_detached"] = True
            _detach_chapters(rows, selected)
        if review.detaches_catalog or (
            isinstance(error, dict) and error.get("source") in _sources(selected)
        ):
            diagnostics.pop("provider_refresh_error", None)
        arc.diagnostics = diagnostics
        arc.revision += 1
        await db.execute(
            delete(Entry)
            .where(
                Entry.provider_name.in_(_sources(selected)),
                Entry.cache_kind == "source-read-v1",
                Entry.request["operation"]
                .as_string()
                .in_(("story_arc_details", "story_arc_issues")),
                Entry.request["external_id"].as_string() == selected.external_id,
            )
            .execution_options(synchronize_session=False)
        )
        await db.flush()
        if review.baseline:
            await save_metadata_baselines(
                db, [MetadataBaselineWrite(arc_id, review.baseline, revision)], workflow="unlink"
            )
        if "image_url" in review.cleared:
            await review_arc_cover_cache(db, arc_id, remove=review.artwork)
