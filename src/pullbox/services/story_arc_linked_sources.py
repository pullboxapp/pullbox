"""Verified Story Arc sources and priority-ordered, complete catalog reads."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, NamedTuple

from sqlalchemy import select

from pullbox.config import get_settings
from pullbox.core.metadata_identity import IdentityEvidenceKind, MetadataEntityKind, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState as State
from pullbox.models.metadata_identity import StoryArcIdentityEvent
from pullbox.models.story_arc import StoryArcExternalIdentity
from pullbox.schemas.metadata_arc_catalog import ArcCatalogSelection
from pullbox.schemas.metadata_identity_review import IdentityClaimRead, IdentityReviewRead
from pullbox.schemas.metadata_sources import MetadataDomain, SourceCapability, SourceDescriptor
from pullbox.services.metadata_arc_catalog import GcdLocalRevalidationError
from pullbox.services.metadata_arc_commands import fetch_current_arc_catalog
from pullbox.services.metadata_discovery import describe_source_policies
from pullbox.services.metadata_identity_review import (
    is_explicit_unlink,
    list_identity_claims,
    preview_identity_review,
)
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.story_arc_catalog_types import StoryArcCatalogError

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.story_arc import StoryArc
    from pullbox.services.story_arc_catalog_types import StoryArcCatalogPreview

KIND = MetadataEntityKind.STORY_ARC
LABELS = {"comicvine": "Comic Vine", "metron": "Metron", "gcd": "GCD", "locg": "LOCG"}


class ArcIdentity(NamedTuple):
    external_id: str
    state: State | None
    source_url: str | None


async def arc_identities(session: AsyncSession, arc: StoryArc) -> dict[str, ArcIdentity]:
    bindings = list(
        await session.scalars(
            select(StoryArcExternalIdentity).where(
                StoryArcExternalIdentity.story_arc_id == arc.id,
                StoryArcExternalIdentity.namespace == "story_arc",
            )
        )
    )
    result = {
        b.source: ArcIdentity(b.external_id, b.verification_state, b.source_url) for b in bindings
    }
    # Legacy Comic Vine claims predate verification state. Never override a stale
    # or conflicting explicit claim with the compatibility column.
    if arc.comicvine_id and "comicvine" not in result:
        result["comicvine"] = ArcIdentity(str(arc.comicvine_id), State.VERIFIED, None)
    return result


async def verified_ids(session: AsyncSession, arc: StoryArc) -> dict[str, str]:
    return {
        ns: identity.external_id
        for ns, identity in (await arc_identities(session, arc)).items()
        if identity.state is State.VERIFIED
    }


async def _retired_suggestions(session: AsyncSession, arc_id: int, ids: list[int]) -> set[int]:
    """Old crosswalks are audit evidence, not suggestions after the reporter is removed."""
    if not ids:
        return set()
    event = StoryArcIdentityEvent
    removed = {
        (row.identity_namespace.value, row.external_id): row.id
        for row in await session.scalars(
            select(event)
            .where(
                event.story_arc_id == arc_id,
                event.verification_state == State.REJECTED,
                event.evidence_kind == IdentityEvidenceKind.USER_SELECTION,
            )
            .order_by(event.id)
        )
        if is_explicit_unlink(row.request_json, KIND, arc_id)
    }
    retired = set()
    if removed:
        for eid, payload in await session.execute(
            select(event.id, event.request_json).where(
                event.story_arc_id == arc_id,
                event.id.in_(ids),
                event.evidence_kind == IdentityEvidenceKind.PROVIDER_CROSSWALK,
            )
        ):
            try:
                source = json.loads(payload)["origin"]["source_identity"]
                if removed.get((source["namespace"], source["external_id"]), 0) > eid:
                    retired.add(eid)
            except (KeyError, TypeError, ValueError):
                retired.add(eid)
    return retired


async def suggestions(session: AsyncSession, arc_id: int) -> list[IdentityClaimRead]:
    rows, _ = await list_identity_claims(session, KIND, arc_id, limit=200, offset=0)
    pending = [
        c
        for row in rows
        if (c := IdentityClaimRead.model_validate(row)).verification_state is State.OBSERVED
    ]
    retired = await _retired_suggestions(session, arc_id, [c.event_id for c in pending])
    return [c for c in pending if c.event_id not in retired]


async def reporting_providers(
    session: AsyncSession, arc_id: int, claims: list[IdentityClaimRead]
) -> dict[int, str]:
    names = {}
    for event_id, payload in await session.execute(
        select(StoryArcIdentityEvent.id, StoryArcIdentityEvent.request_json).where(
            StoryArcIdentityEvent.story_arc_id == arc_id,
            StoryArcIdentityEvent.id.in_([c.event_id for c in claims]),
        )
    ):
        try:
            ns = json.loads(payload)["origin"]["source_identity"]["namespace"]
            names[event_id] = LABELS[ns]
        except (TypeError, ValueError, KeyError):
            continue
    return names


async def catalog_sources(session: AsyncSession) -> list[SourceDescriptor]:
    policies = describe_source_policies(
        await read_source_policies(session),
        gcd_api_enabled=get_settings().metadata_gcd_api_v2_enabled,
    )
    return [
        p
        for p in sorted(
            policies,
            key=lambda p: (
                p.domain_priorities.get(MetadataDomain.STORY_ARCS, p.priority),
                p.source.value,
            ),
        )
        if p.enabled
        and p.revision > 0
        and p.availability is None
        and {SourceCapability.STORY_ARC_DETAILS, SourceCapability.STORY_ARC_ISSUES}.issubset(
            p.capabilities
        )
    ]


async def choices(session: AsyncSession, ids: dict[str, str]) -> list[ArcCatalogSelection]:
    return [
        ArcCatalogSelection(
            source=p.source, external_id=ids[p.identity_namespace.value], source_revision=p.revision
        )
        for p in await catalog_sources(session)
        if p.identity_namespace.value in ids
    ]


async def fetch_first(
    session: AsyncSession,
    options: list[ArcCatalogSelection],
    *,
    origin: MetadataSource | None = None,
) -> tuple[StoryArcCatalogPreview, list[MetadataSource]]:
    skipped: list[MetadataSource] = []
    revalidation: GcdLocalRevalidationError | None = None
    rejected_id: str | None = None
    last_failure: StoryArcCatalogError | None = None
    for option in options:
        # Local and API share GCD IDs. Never substitute a different arc.
        if (
            rejected_id
            and option.source is MetadataSource.GCD_API_V2
            and option.external_id != rejected_id
        ):
            continue
        try:
            preview = await fetch_current_arc_catalog(
                session,
                option,
                gcd_api_enabled=get_settings().metadata_gcd_api_v2_enabled,
                refresh_existing=True,
            )
            if (
                preview.source is not option.source
                or preview.metadata.provider_id != option.external_id
            ):
                raise StoryArcCatalogError(
                    "identity_conflict",
                    "The provider returned a different arc. Nothing was changed.",
                )
            if not preview.membership_complete:
                raise StoryArcCatalogError(
                    "incomplete_membership", "The source returned an incomplete list."
                )
            return preview, skipped
        except StoryArcCatalogError as exc:
            if isinstance(exc, GcdLocalRevalidationError):
                revalidation = exc
                rejected_id = option.external_id
            if exc.code not in {"incomplete_membership", "source_timeout", "source_unavailable"}:
                raise
            last_failure = exc
            skipped.append(option.source)
    if revalidation:
        raise revalidation
    if last_failure:
        raise last_failure
    raise StoryArcCatalogError(
        "unavailable", "No enabled source can read the linked arc. Check Metadata settings."
    )


async def link_proposal(
    session: AsyncSession, arc: StoryArc, event_id: int
) -> tuple[IdentityReviewRead, StoryArcCatalogPreview]:
    arc_id = arc.id
    review = IdentityReviewRead.model_validate(
        await preview_identity_review(session, KIND, arc_id, event_id)
    )
    if (
        review.verification_state is not State.OBSERVED
        or await _retired_suggestions(session, arc_id, [event_id])
        or review.owner_local_id not in {None, arc_id}
        or review.current_external_id not in {None, review.external_id}
    ):
        raise StoryArcCatalogError(
            "identity_conflict",
            "This suggestion is no longer available or already belongs to another arc.",
        )
    ids = await verified_ids(session, arc)
    preview, _ = await fetch_first(
        session, await choices(session, {review.identity_namespace.value: review.external_id})
    )
    check_cross_identities(preview, ids)
    return review, preview


def check_cross_identities(preview: StoryArcCatalogPreview, ids: dict[str, str]) -> None:
    if preview.source_evidence is None or any(
        x.entity_kind is not KIND
        or (x.namespace.value in ids and ids[x.namespace.value] != x.external_id)
        for x in preview.source_evidence.arc.cross_identities
    ):
        raise StoryArcCatalogError(
            "identity_conflict", "The provider identifies a different arc than the existing links."
        )
