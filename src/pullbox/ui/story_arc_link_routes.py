"""Operator review of a provider-reported Story Arc identity, separate from membership."""

import hashlib
import json
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from starlette.responses import Response

from pullbox.api.deps import AuthenticatedUser, DbSession, InteractiveOperatorUser
from pullbox.core.metadata_identity import MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationAction
from pullbox.models.story_arc import StoryArc, StoryArcLifecycle
from pullbox.schemas.metadata_arc_catalog import ArcCatalogSelection
from pullbox.schemas.metadata_sources import SourceStatus, StoryArcPreviewQuery
from pullbox.services.metadata_arc_catalog import GcdLocalRevalidationError, StoryArcSourceError
from pullbox.services.metadata_identity_review import apply_identity_review
from pullbox.services.metadata_provider_pages import provider_page
from pullbox.services.story_arc_catalog_identity import require_catalog_source_revision
from pullbox.services.story_arc_catalog_types import StoryArcCatalogError, StoryArcCatalogPreview
from pullbox.services.story_arc_link_compare import chapter_keys, compare_catalog
from pullbox.services.story_arc_linked_sources import (
    KIND,
    LABELS,
    arc_identities,
    choices,
    fetch_first,
    link_proposal,
    reporting_providers,
    suggestions,
    verified_ids,
)
from pullbox.services.story_arc_publication_review import order_block
from pullbox.services.story_arc_service import StoryArcService, StoryArcServiceError
from pullbox.ui.metadata_series_search import SOURCE_LABELS
from pullbox.ui.story_arc_catalog_routes import _members, _redirect, _render

router = APIRouter()


def _modal_review(request: Request) -> bool:
    return request.headers.get("HX-Target") == "arc-provider-review-content"


def _proof(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


async def _local_proof(session: DbSession, arc: StoryArc) -> str:
    saved = await chapter_keys(session, arc.id)
    return _proof(
        [
            arc.revision,
            await verified_ids(session, arc),
            [(r.member_id, r.keys, sorted(r.blocked), r.constraints) for r in saved],
        ]
    )


async def linked_order(
    arc: StoryArc,
    request: Request,
    username: str,
    session: DbSession,
    source: MetadataSource,
    options: list[ArcCatalogSelection],
    *,
    confirm: str | None = None,
) -> Response:
    selection = [o for o in options if o.source is source]
    arc_id, name, revision = arc.id, arc.name, arc.revision
    error, blocked, fingerprint = "", "", ""
    rows: list[tuple[str, int, int]] = []
    delta = None
    try:
        if not selection:
            raise ValueError("This source has no verified, enabled link to this arc.")
        proof = await _local_proof(session, arc)
        preview, _ = await fetch_first(session, selection)
        delta = await compare_catalog(session, arc_id, preview)
        if confirm is not None:
            locked = await session.scalar(
                update(StoryArc)
                .where(
                    StoryArc.id == arc_id,
                    StoryArc.revision == revision,
                    StoryArc.lifecycle == StoryArcLifecycle.ACTIVE,
                )
                .values(revision=StoryArc.revision)
                .returning(StoryArc.id)
            )
            if locked is None:
                raise ValueError("The arc changed. Preview its current order again.")
        arc = await _arc(session, arc_id)
        if proof != await _local_proof(session, arc):
            raise ValueError("The chapter links changed. Preview the current order again.")
        await require_catalog_source_revision(session, preview)
        members = await StoryArcService().list_memberships(session, arc_id)
        blocked = await order_block(session, arc, members)
        positions = {m.id: m.sequence_number for m in members}
        titles = dict(delta.matched)
        rows = [
            (titles[mid], positions[mid], i)
            for i, mid in enumerate(delta.order, 1)
            if positions[mid] != i
        ]
        fingerprint = _proof([arc_id, proof, preview.fingerprint, delta.order])
        if confirm is not None:
            if not rows or blocked or confirm != fingerprint:
                raise ValueError(
                    blocked or "The comparison changed. Preview the current order again."
                )
            await StoryArcService().reorder_memberships(
                session, arc_id, ordered_membership_ids=delta.order, expected_revision=revision
            )
            await session.commit()
            return _redirect(request, f"/story-arcs/{arc_id}?notice=publication-order")
    except (StoryArcServiceError, ValueError, IntegrityError) as exc:
        await session.rollback()
        error = (
            str(exc)
            if not isinstance(exc, IntegrityError)
            else "The comparison changed. Preview again."
        )
    return _render(
        request,
        username,
        "pages/story_arc_linked_comparison.html",
        arc_id=arc_id,
        name=name,
        mode="order",
        options=options,
        selected_source=source.value,
        source_labels=SOURCE_LABELS,
        source_label=SOURCE_LABELS[source],
        delta=delta,
        rows=rows,
        blocked=blocked,
        fingerprint=fingerprint,
        error=error,
    )


@router.post("/story-arcs/{arc_id}/linked-order/{source}", include_in_schema=False)
async def confirm_linked_order(
    arc_id: int,
    source: MetadataSource,
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    fingerprint: Annotated[str, Form(pattern="^[a-f0-9]{64}$")],
) -> Response:
    arc = await _arc(session, arc_id)
    return await linked_order(
        arc,
        request,
        user.username,
        session,
        source,
        await choices(session, await verified_ids(session, arc)),
        confirm=fingerprint,
    )


async def priority_refresh(
    arc: StoryArc,
    origin: StoryArcPreviewQuery | None,
    request: Request,
    username: str,
    session: DbSession,
    error: str,
) -> Response | None:
    from pullbox.ui.story_arc_source_routes import source_refresh_preview

    ids = await verified_ids(session, arc)
    if (
        origin is not None
        and len(ids) == 1
        and ids.get(origin.source.identity_namespace.value) == origin.external_id
        and origin.source.identity_namespace.value != "gcd"
    ):
        return None
    arc_id, name = arc.id, arc.name
    options = await choices(session, ids)
    if (
        origin is not None
        and len(options) == 1
        and options[0].source == origin.source
        and options[0].external_id == origin.external_id
    ):
        return None
    preview: StoryArcCatalogPreview | None = None
    skipped: list[MetadataSource] = []
    delta = None
    message = ""
    rejected_revision = None
    try:
        proof = await _local_proof(session, arc)
        preview, skipped = await fetch_first(
            session, options, origin=origin.source if origin else None
        )
        current = await _arc(session, arc_id)
        if (
            proof != await _local_proof(session, current)
            or (await verified_ids(session, current)).get(preview.source.identity_namespace.value)
            != preview.metadata.provider_id
        ):
            raise ValueError("The linked providers changed. Check again.")
        if (
            origin
            and preview.source == origin.source
            and preview.metadata.provider_id == origin.external_id
        ):
            return await source_refresh_preview(
                current,
                origin,
                request,
                username,
                session,
                error,
                preview,
                tuple(SOURCE_LABELS[s] for s in skipped),
            )
        delta = await compare_catalog(session, arc_id, preview)
        if proof != await _local_proof(session, await _arc(session, arc_id)):
            raise ValueError("The chapter links changed. Check again.")
    except GcdLocalRevalidationError as exc:
        rejected_revision = exc.source_revision
        message = str(exc)
    except (StoryArcCatalogError, ValueError) as exc:
        message = str(exc)
    return _render(
        request,
        username,
        "pages/story_arc_linked_comparison.html",
        arc_id=arc_id,
        name=name,
        mode="updates",
        story_arc_id=arc_id,
        source_revision=rejected_revision,
        revalidate_gcd=rejected_revision is not None,
        source_label=SOURCE_LABELS[preview.source] if preview else "",
        skipped=[SOURCE_LABELS[s] for s in skipped],
        delta=delta,
        error=message,
    )


async def _arc(session: DbSession, arc_id: int) -> StoryArc:
    arc = await session.get(StoryArc, arc_id)
    if not arc:
        raise HTTPException(404, "Story arc not found")
    return arc


@router.get("/story-arcs/{arc_id}/provider-links", include_in_schema=False)
async def arc_links(
    arc_id: int, request: Request, user: AuthenticatedUser, session: DbSession
) -> Response:
    arc = await _arc(session, arc_id)
    linked = await arc_identities(session, arc)
    pending = (
        [s for s in await suggestions(session, arc_id) if s.identity_namespace.value not in linked]
        if arc.lifecycle is StoryArcLifecycle.ACTIVE
        else []
    )
    return _render(
        request,
        user.username,
        "partials/story_arc_provider_links.html",
        arc=arc,
        linked=linked,
        provider_pages={
            provider: await provider_page(
                session, "story_arc", provider, link.external_id, link.state, link.source_url
            )
            for provider, link in linked.items()
        },
        labels=LABELS,
        suggestions=pending,
        reported=await reporting_providers(session, arc_id, pending),
    )


@router.get("/story-arcs/{arc_id}/provider-links/{event_id}", include_in_schema=False)
async def review_arc_link(
    arc_id: int, event_id: int, request: Request, user: InteractiveOperatorUser, session: DbSession
) -> Response:
    arc = await _arc(session, arc_id)
    name, username = arc.name, user.username
    review = preview = None
    error = ""
    retry_event = None
    if arc.lifecycle is StoryArcLifecycle.ACTIVE:
        try:
            review, preview = await link_proposal(session, arc, event_id)
        except StoryArcSourceError as exc:
            retry_event = event_id
            if exc.source_status is SourceStatus.RATE_LIMITED:
                delay = exc.retry_after_seconds
                when = (
                    f"in about {(delay + 59) // 60} min"
                    if delay
                    else "after the provider cooldown ends"
                )
                error = f"The provider is limiting requests. Try again {when}. Nothing was linked."
            else:
                error = str(exc)
        except (StoryArcServiceError, ValueError) as exc:
            error = str(exc)
    else:
        error = "Archived arcs cannot be linked."
    return _render(
        request,
        username,
        "partials/story_arc_provider_link_review.html"
        if _modal_review(request)
        else "pages/story_arc_provider_link.html",
        modal=_modal_review(request),
        arc_id=arc_id,
        name=name,
        review=review,
        retry_event=retry_event,
        preview=preview,
        labels=LABELS,
        error=error,
        members=_members(preview) if preview else [],
    )


@router.post("/story-arcs/{arc_id}/provider-links/{event_id}", include_in_schema=False)
async def confirm_arc_link(
    arc_id: int,
    event_id: int,
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    fingerprint: Annotated[str, Form(pattern="^[a-f0-9]{64}$")],
    catalog_fingerprint: Annotated[str, Form(pattern="^[a-f0-9]{64}$")],
    revision: Annotated[int, Form(ge=1)],
) -> Response:
    arc = await _arc(session, arc_id)
    user_id, username, name = user.id, user.username, arc.name
    try:
        review, preview = await link_proposal(session, arc, event_id)
        current = await session.get(StoryArc, arc_id, populate_existing=True, with_for_update=True)
        if (
            current is None
            or current.lifecycle is not StoryArcLifecycle.ACTIVE
            or review.fingerprint != fingerprint
            or preview.fingerprint != catalog_fingerprint
            or review.review_revision != revision
        ):
            raise ValueError("The evidence changed.")
        await require_catalog_source_revision(session, preview)
        await apply_identity_review(
            session,
            KIND,
            arc_id,
            event_id,
            action=IdentityVerificationAction.CONFIRM,
            fingerprint=fingerprint,
            review_revision=revision,
            actor_user_id=user_id,
        )
        await session.commit()
    except (StoryArcServiceError, ValueError, IntegrityError):
        await session.rollback()
        return _render(
            request,
            username,
            "partials/story_arc_provider_link_review.html"
            if _modal_review(request)
            else "pages/story_arc_provider_link.html",
            modal=_modal_review(request),
            arc_id=arc_id,
            name=name,
            retry_event=event_id,
            error="The link could not be verified. Nothing was changed; review it again.",
        )
    if _modal_review(request):
        return Response(status_code=204, headers={"HX-Trigger": "arc-provider-linked"})
    return _redirect(request, f"/story-arcs/{arc_id}#linked-providers")
