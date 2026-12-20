"""In-place provider search and explicit link confirmation for existing catalog arcs."""

from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Path, Query, Request
from sqlalchemy.exc import IntegrityError
from starlette.responses import Response

from pullbox.api.deps import DbSession, InteractiveOperatorUser
from pullbox.core.exceptions import ValidationError
from pullbox.core.metadata_identity import ExternalIdentityRef, IdentityNamespace, MetadataSource
from pullbox.models import StoryArc
from pullbox.models.story_arc import StoryArcLifecycle
from pullbox.services.cover_cache_service import ArcCoverChangedError
from pullbox.services.issue_unlink_library import UnlinkBlockedError
from pullbox.services.story_arc_linked_sources import (
    KIND,
    LABELS,
    arc_identities,
    reporting_providers,
    suggestions,
)
from pullbox.services.story_arc_manual_link import (
    link_sources,
    save_search_link,
    search_link_preview,
)
from pullbox.services.story_arc_service import StoryArcServiceError
from pullbox.services.story_arc_unlink import CHANGED, preview_arc_unlink, unlink_arc_provider
from pullbox.ui.metadata_arc_search import arc_search_context
from pullbox.ui.metadata_series_search import SOURCE_LABELS
from pullbox.ui.story_arc_catalog_routes import _members, _render

router = APIRouter()
_Key = Annotated[str, Path(pattern=r"^[1-9][0-9]{0,254}$")]


async def _get_arc(session: DbSession, arc_id: int) -> StoryArc:
    arc = await session.get(StoryArc, arc_id)
    if arc is None:
        raise HTTPException(404, "Story Arc not found")
    return arc


@router.get("/story-arcs/{arc_id}/link-provider", include_in_schema=False)
async def arc_provider_picker(
    arc_id: int,
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    source: MetadataSource | None = None,
    q: Annotated[str, Query(max_length=200)] = "",
    page: Annotated[int, Query(ge=1, le=100)] = 1,
) -> Response:
    arc = await _get_arc(session, arc_id)
    username, name = user.username, arc.name
    sources = await link_sources(session, arc)
    available = [p.source for p in sources]
    linked = await arc_identities(session, arc)
    pending = (
        [s for s in await suggestions(session, arc_id) if s.identity_namespace.value not in linked]
        if arc.lifecycle is StoryArcLifecycle.ACTIVE
        else []
    )
    reported = await reporting_providers(session, arc_id, pending)
    base = f"/story-arcs/{arc_id}/link-provider"
    chosen = source or next(iter(available), None)
    results: dict[str, object] = {}
    if source and source not in available:
        results["error_message"] = "This provider is no longer available to link."
    elif chosen and q.strip():
        results = await arc_search_context(
            request, session, q=q, page=page, source=chosen, base_url=base, linking=True
        )
    return _render(
        request,
        username,
        "partials/story_arc_link_picker.html",
        arc={"id": arc_id},
        title_query=q if q else name,
        picker_url=base,
        selected=chosen,
        providers=[(s.value, SOURCE_LABELS[s]) for s in available],
        search=results,
        labels=LABELS,
        linked={},
        suggestions=pending,
        reported=reported,
    )


async def _review(
    arc_id: int,
    source: MetadataSource,
    external_id: str,
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    fingerprint: str | None,
) -> Response:
    arc = await _get_arc(session, arc_id)
    name, username, user_id = arc.name, user.username, user.id
    detached = arc.diagnostics.get("catalog_detached")
    url = f"/story-arcs/{arc_id}/link-provider/{source.value}/{external_id}"
    try:
        preview, proof = await search_link_preview(session, arc, source, external_id)
        if fingerprint is not None:
            await save_search_link(session, arc_id, preview, fingerprint, user_id)
            await session.commit()
            if detached:
                return Response(status_code=204, headers={"HX-Refresh": "true"})
            return Response(status_code=204, headers={"HX-Trigger": "arc-provider-linked"})
        return _render(
            request,
            username,
            "partials/story_arc_provider_link_review.html",
            modal=True,
            arc_id=arc_id,
            name=name,
            preview=preview,
            members=_members(preview),
            search_url=url,
            search_proof=proof,
            labels=LABELS,
        )
    except (StoryArcServiceError, ValueError, ValidationError, IntegrityError) as exc:
        await session.rollback()
        message = (
            "The link changed. Review this match again."
            if isinstance(exc, IntegrityError)
            else str(exc)
        )
        return _render(
            request,
            username,
            "partials/story_arc_provider_link_review.html",
            modal=True,
            arc_id=arc_id,
            search_url=url,
            error=message,
        )


@router.get("/story-arcs/{arc_id}/link-provider/{source}/{external_id}", include_in_schema=False)
async def preview_arc_search_link(
    arc_id: int,
    source: MetadataSource,
    external_id: _Key,
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
) -> Response:
    return await _review(arc_id, source, external_id, request, user, session, None)


@router.post("/story-arcs/{arc_id}/link-provider/{source}/{external_id}", include_in_schema=False)
async def confirm_arc_search_link(
    arc_id: int,
    source: MetadataSource,
    external_id: _Key,
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    fingerprint: Annotated[str, Form(pattern="^[a-f0-9]{64}$")],
) -> Response:
    return await _review(arc_id, source, external_id, request, user, session, fingerprint)


_UNLINK = "/story-arcs/{arc_id}/unlink-provider/{namespace}/{external_id}"
_COVER_ERROR = (
    "The cached Story Arc cover changed or is unsafe to remove. "
    "Check the cover cache and preview again."
)


@router.get(_UNLINK, include_in_schema=False)
async def preview_arc_provider_unlink(
    arc_id: int,
    namespace: IdentityNamespace,
    external_id: _Key,
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
) -> Response:
    arc = await _get_arc(session, arc_id)
    username = user.username
    try:
        selected = ExternalIdentityRef(namespace, KIND, external_id)
        review = await preview_arc_unlink(session, arc, selected, user.id)
    except UnlinkBlockedError as exc:
        return _render(request, username, "partials/story_arc_unlink.html", error=str(exc))
    except ArcCoverChangedError:
        return _render(request, username, "partials/story_arc_unlink.html", error=_COVER_ERROR)
    except (ValueError, StoryArcServiceError):
        return _render(request, username, "partials/story_arc_unlink.html", error=CHANGED)
    return _render(
        request,
        username,
        "partials/story_arc_unlink.html",
        review=review,
        selected=selected,
        labels=LABELS,
        arc_id=arc_id,
    )


@router.post(_UNLINK, include_in_schema=False)
async def confirm_arc_provider_unlink(
    arc_id: int,
    namespace: IdentityNamespace,
    external_id: _Key,
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    fingerprint: Annotated[str, Form(pattern="^[a-f0-9]{64}$")],
) -> Response:
    username = user.username
    try:
        selected = ExternalIdentityRef(namespace, KIND, external_id)
        await unlink_arc_provider(session, arc_id, selected, user.id, fingerprint)
        await session.commit()
    except UnlinkBlockedError as exc:
        await session.rollback()
        return _render(request, username, "partials/story_arc_unlink.html", error=str(exc))
    except ArcCoverChangedError:
        await session.rollback()
        return _render(request, username, "partials/story_arc_unlink.html", error=_COVER_ERROR)
    except (ValueError, StoryArcServiceError, IntegrityError):
        await session.rollback()
        return _render(request, username, "partials/story_arc_unlink.html", error=CHANGED)
    return Response(status_code=204, headers={"HX-Refresh": "true"})
