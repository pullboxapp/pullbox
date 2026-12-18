"""Review an existing arc against a chosen catalog. Only confirmation writes an identity."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import select

from pullbox.core.metadata_identity import (
    ExactIdentityEvidence,
    ExternalIdentityRef,
    IdentityEvidenceKind,
)
from pullbox.core.metadata_identity_events import IdentityEventEvidence, IdentityEventRequest
from pullbox.core.metadata_identity_state import IdentityVerificationAction as Action
from pullbox.core.metadata_identity_state import IdentityVerificationState as State
from pullbox.models import StoryArc
from pullbox.models.metadata_identity import StoryArcIdentityEvent
from pullbox.models.story_arc import StoryArcLifecycle
from pullbox.schemas.metadata_arc_catalog import ArcCatalogSelection
from pullbox.schemas.metadata_identity_review import IdentityReviewRead
from pullbox.schemas.metadata_sources import ProviderStoryArcRead, SourceCapability
from pullbox.services.metadata_arc_commands import saved_arc_source
from pullbox.services.metadata_identity_review import (
    apply_identity_review,
    is_explicit_unlink,
    preview_identity_review,
    record_identity_observation,
)
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.story_arc_catalog_identity import (
    catalog_owners,
    require_catalog_source_revision,
)
from pullbox.services.story_arc_linked_sources import (
    KIND,
    arc_identities,
    catalog_sources,
    check_cross_identities,
    fetch_first,
    verified_ids,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.metadata_identity import MetadataSource
    from pullbox.schemas.metadata_sources import SourceDescriptor
    from pullbox.services.story_arc_catalog_types import StoryArcCatalogPreview


async def link_sources(session: AsyncSession, arc: StoryArc) -> list[SourceDescriptor]:
    if arc.lifecycle is not StoryArcLifecycle.ACTIVE or not (
        arc.comicvine_id or saved_arc_source(arc) or arc.diagnostics.get("catalog_detached")
    ):
        return []
    occupied = await arc_identities(session, arc)
    return [
        p
        for p in await catalog_sources(session)
        if p.identity_namespace.value not in occupied
        and SourceCapability.STORY_ARC_SEARCH in p.capabilities
    ]


def _check_saved_crosswalk(
    arc: StoryArc, source: MetadataSource, key: str, linked: dict[str, str]
) -> None:
    origin = saved_arc_source(arc)
    if origin is None or linked.get(origin.source.identity_namespace.value) != origin.external_id:
        return
    snapshot = arc.diagnostics["provider_catalog"]["snapshot"]
    evidence = snapshot.get("source_evidence")
    if evidence is None:
        return
    try:
        reported = ProviderStoryArcRead.model_validate(evidence["arc"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            "The saved provider evidence cannot be verified. Review the existing link."
        ) from exc
    if reported.source != origin.source or reported.external_id != origin.external_id:
        raise ValueError("The saved chapter catalog no longer matches its linked provider.")
    if any(
        identity.namespace == source.identity_namespace
        and (identity.entity_kind is not KIND or identity.external_id != key)
        for identity in reported.cross_identities
    ):
        raise ValueError(
            "The linked provider identifies this arc with a different provider ID. "
            "Review its suggested match."
        )


async def _proof(session: AsyncSession, arc: StoryArc, preview: StoryArcCatalogPreview) -> str:
    source, key = preview.source, preview.metadata.provider_id
    if not any(
        p.source is source and p.revision == preview.source_revision
        for p in await link_sources(session, arc)
    ):
        raise ValueError(
            "This source is no longer available to link. Review the provider choices again."
        )
    if await catalog_owners(session, KIND, [key], source):
        raise ValueError(
            "This provider identity already belongs to a Story Arc. Nothing was linked."
        )
    existing = await verified_ids(session, arc)
    _check_saved_crosswalk(arc, source, key, existing)
    check_cross_identities(preview, existing)
    event = (
        await session.execute(
            select(StoryArcIdentityEvent.id, StoryArcIdentityEvent.verification_state)
            .where(
                StoryArcIdentityEvent.story_arc_id == arc.id,
                StoryArcIdentityEvent.identity_namespace == source.identity_namespace,
                StoryArcIdentityEvent.external_id == key,
            )
            .order_by(StoryArcIdentityEvent.id.desc())
            .limit(1)
        )
    ).one_or_none()
    if event and event.verification_state is State.REJECTED:
        decision = await session.scalar(
            select(StoryArcIdentityEvent.request_json)
            .where(
                StoryArcIdentityEvent.story_arc_id == arc.id,
                StoryArcIdentityEvent.identity_namespace == source.identity_namespace,
                StoryArcIdentityEvent.external_id == key,
                StoryArcIdentityEvent.evidence_kind == IdentityEvidenceKind.USER_SELECTION,
            )
            .order_by(StoryArcIdentityEvent.id.desc())
            .limit(1)
        )
        if not decision or not is_explicit_unlink(decision, KIND, arc.id):
            raise ValueError(
                "This identity has an existing decision and cannot be linked from search."
            )
    elif event and event.verification_state is not State.OBSERVED:
        raise ValueError("This identity has an existing decision and cannot be linked from search.")
    value = [
        arc.id,
        arc.name,
        arc.revision,
        existing,
        event.id if event else None,
        source.value,
        key,
        preview.fingerprint,
    ]
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


async def search_link_preview(
    session: AsyncSession, arc: StoryArc, source: MetadataSource, key: str
) -> tuple[StoryArcCatalogPreview, str]:
    arc_id = arc.id
    option = next((p for p in await link_sources(session, arc) if p.source is source), None)
    if option is None:
        raise ValueError(
            "This provider is not available to link. Review the provider choices again."
        )
    _check_saved_crosswalk(arc, source, key, await verified_ids(session, arc))
    preview, _ = await fetch_first(
        session,
        [ArcCatalogSelection(source=source, external_id=key, source_revision=option.revision)],
    )
    current = await session.get(StoryArc, arc_id, populate_existing=True)
    if current is None:
        raise ValueError("This Story Arc no longer exists.")
    return preview, await _proof(session, current, preview)


async def save_search_link(
    session: AsyncSession,
    arc_id: int,
    preview: StoryArcCatalogPreview,
    fingerprint: str,
    user_id: int,
) -> None:
    async with metadata_write_scope(session):
        current = await session.get(StoryArc, arc_id, populate_existing=True, with_for_update=True)
        await require_catalog_source_revision(session, preview)
        if current is None or fingerprint != await _proof(session, current, preview):
            raise ValueError(
                "The arc or provider chapters changed. Review the match again before linking."
            )
        identity = ExternalIdentityRef(
            preview.source.identity_namespace, KIND, preview.metadata.provider_id
        )
        evidence = IdentityEventEvidence(
            ExactIdentityEvidence(identity, IdentityEvidenceKind.PROVIDER_RESULT, preview.source),
            preview.fingerprint,
            source_identity=identity,
        )
        event = await record_identity_observation(
            session, IdentityEventRequest(uuid4(), arc_id, Action.OBSERVE, evidence)
        )
        review = IdentityReviewRead.model_validate(
            await preview_identity_review(session, KIND, arc_id, event.event_id)
        )
        if (
            # _proof above limits rejected claims to deliberate unlinks.
            review.verification_state not in {State.OBSERVED, State.REJECTED}
            or review.owner_local_id is not None
            or review.current_external_id is not None
        ):
            raise ValueError("This provider link changed. Review it again.")
        await apply_identity_review(
            session,
            KIND,
            arc_id,
            event.event_id,
            action=Action.CONFIRM,
            fingerprint=review.fingerprint,
            review_revision=review.review_revision,
            actor_user_id=user_id,
        )
