"""Normal-navigation Story Arc management UI routes."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Literal
from urllib.parse import urlencode
from uuid import UUID  # noqa: TC003 - FastAPI resolves this route parameter at runtime.

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from starlette.responses import Response

from pullbox.api.deps import (  # noqa: TC001 - FastAPI resolves route annotations at runtime.
    AuthenticatedUser,
    DbSession,
    InteractiveOperatorUser,
)
from pullbox.config import get_settings
from pullbox.core.exceptions import NotFoundError, ValidationError
from pullbox.core.metadata_identity import MetadataSource
from pullbox.core.story_arc_naming import (
    DEFAULT_STORY_ARC_FILE_TEMPLATE,
    DEFAULT_STORY_ARC_FOLDER_TEMPLATE,
)
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcLifecycle,
    StoryArcSourceKind,
)
from pullbox.services.issue_file_service import resolve_configured_utility_trash_dir
from pullbox.services.reader_arc_bookmarks import load_arc_read_action
from pullbox.services.reader_arc_order import reader_arc_exists
from pullbox.services.story_arc_chapter_matches import preview_chapters
from pullbox.services.story_arc_cleanup import enqueue_reviewed_cleanup, preview_cleanup
from pullbox.services.story_arc_deletion import (
    delete_reviewed_arc,
    preview_arc_deletion,
    review_arc_placement_paths,
)
from pullbox.services.story_arc_editing_policy import (
    StoryArcManualEditingDisabledError,
    require_manual_arc_edit,
)
from pullbox.services.story_arc_file_defaults import load_story_arc_file_defaults
from pullbox.services.story_arc_managed_reorder import (
    StoryArcManagedReorderError,
    StoryArcManagedReorderService,
    StoryArcReorderPreview,
)
from pullbox.services.story_arc_member_cleanup import enqueue_member_recovery
from pullbox.services.story_arc_member_review import member_files, sharing_arcs
from pullbox.services.story_arc_placement_integration import (
    STORY_ARC_PLACEMENT_POLICY_SCHEMA_VERSION,
    StoryArcPlacementIntegrationError,
    StoryArcPlacementPolicyInput,
    StoryArcPlacementPolicyMode,
    StoryArcPlacementSyncService,
    validate_story_arc_placement_policy_input,
)
from pullbox.services.story_arc_search_targets import load_story_arc_search_eligible_counts
from pullbox.services.story_arc_series_review import (
    outside_issues,
    related_series,
    series_files,
    series_peers,
)
from pullbox.services.story_arc_service import (
    StoryArcConflictError,
    StoryArcNotFoundError,
    StoryArcProviderIdentityError,
    StoryArcService,
    StoryArcServiceError,
    StoryArcValidationError,
)
from pullbox.services.story_arc_sync_queue import request_story_arc_sync_now
from pullbox.services.story_arc_sync_recovery import (
    changed_copy_member,
    finish_changed_copy_work,
    load_story_arc_file_sync_status,
    retry_story_arc_files,
)
from pullbox.ui import (
    story_arc_catalog_routes,
    story_arc_editor_routes,
    story_arc_link_routes,
    story_arc_provider_picker,
    story_arc_source_routes,
)
from pullbox.ui.metadata_arc_search import arc_search_context
from pullbox.ui.story_arc_local_issue_search import search_story_arc_local_issues
from pullbox.ui.story_arc_presenters import (
    load_story_arc_detail,
    load_story_arc_list_page,
    load_story_arc_placement_context,
    load_story_arc_placement_policy_view,
)

router = APIRouter()
router.include_router(story_arc_catalog_routes.router)
router.include_router(story_arc_source_routes.router)
router.include_router(story_arc_link_routes.router)
router.include_router(story_arc_provider_picker.router)
router.include_router(story_arc_editor_routes.router)

_GetTemplates = Callable[[], Jinja2Templates]
_BuildContext = Callable[..., dict[str, object]]

_get_templates: _GetTemplates | None = None
_build_context: _BuildContext | None = None
_story_arc_service = StoryArcService()
_placement_service = StoryArcPlacementSyncService()
_managed_reorder_service = StoryArcManagedReorderService()
_STORY_ARC_VIEW_MODES = {"list", "grid"}


@dataclass(frozen=True, slots=True)
class _StoryArcTemplateUser:
    """Session-independent user fields needed by the shared page shell."""

    username: str


_NOTICE_MESSAGES = {
    "metadata-saved": "Story Arc metadata saved.",
    "publication-order": "Metron publication order applied. Matches and files are unchanged.",
    "catalog-added": (
        "Story arc added with your reviewed reading order. "
        "Canonical files stay in their series folders."
    ),
    "catalog-refreshed": (
        "Provider changes saved. New members need review; existing order, memberships, "
        "and files were preserved."
    ),
    "search-started": (
        "Missing-issue search started. Check each issue for results and download status."
    ),
    "search-running": "A missing-issue search is already running for this arc.",
    "no-searchable": "No missing issues are available to search. Check the reading order.",
    "catalog-placements-started": (
        "Initial arc-file work queued. Refresh to check progress; canonical files stay unchanged."
    ),
    "created": "Story arc created. Add issues when you are ready.",
    "updated": "Story arc monitoring updated.",
    "membership-added": "Issue added to the story arc.",
    "moved-up": "Issue moved up in the reading order.",
    "moved-down": "Issue moved down in the reading order.",
    "already-first": "That issue is already first in the reading order.",
    "already-last": "That issue is already last in the reading order.",
    "resolved": "Story arc entry matched to the canonical issue.",
    "chapters-linked": "Exact chapter matches linked. Reading order and files were left unchanged.",
    "membership-removed": "Issue removed from the story arc. Its canonical record was preserved.",
    "archived": "Story arc archived. Canonical issues and files were preserved.",
    "placement-policy-updated": "Story Arc placement policy saved.",
    "placement-synchronized": "Story Arc placement synchronized.",
    "placement-retried": "Story Arc placement retry completed.",
    "placement-repaired": "Managed Story Arc placement repaired.",
    "placement-trashed": "The arc copy or link is in Trash. The original library comic was kept.",
    "placement-managed-removed": (
        "Pullbox-managed Story Arc artifact removed. The canonical library file was preserved."
    ),
    "placement-reference-forgotten": (
        "Story Arc reference forgotten. The user-owned artifact was preserved."
    ),
}
_ERROR_MESSAGES = {
    "chapter-matches-changed": (
        "The matches changed. Nothing was linked by this request. Review the latest preview."
    ),
    "provider-managed": (
        "This story arc is managed by its metadata provider. Manual membership edits "
        "are not enabled."
    ),
    "provider-identity": (
        "That issue does not match this member's provider identity. Review the provider "
        "changes instead."
    ),
    "conflict": "This story arc changed in another tab. Review the latest state and try again.",
    "not-found": "That story arc entry is no longer available.",
    "reader-issue-gone": "This issue is no longer in your library. Choose another chapter to read.",
    "reader-arc-gone": "This story arc is no longer available. Choose another story arc to read.",
    "validation": "That change could not be saved. Review the fields and try again.",
    "placement": "Placement failed. Review the policy and placement state.",
    "placement-trash": "Could not verify the arc file in Trash. Check the trash folder and retry.",
    "placement-trash-changed": "Trash settings changed. Review the removal before confirming.",
    "placement-protect-library": "This arc path is also a registered library file. It was kept.",
    "placement-protect-import": (
        "Import rollback still tracks this placement. Its file and history were kept."
    ),
    "placement-protect-root": (
        "The placement is no longer in an approved writable arc location. "
        "Check its library root and Story Arc Files settings before retrying. No file was removed."
    ),
    "reorder": "That reorder could not be completed. Review the placement state and try again.",
    "reorder-recovery": (
        "This reorder has unfinished managed-file work. Use the same preview below to retry "
        "recovery; canonical and referenced files remain protected."
    ),
}


def configure_story_arc_routes(
    *,
    get_templates: _GetTemplates,
    build_context: _BuildContext,
) -> None:
    """Provide shared UI runtime dependencies from the facade module."""
    global _get_templates, _build_context
    _get_templates = get_templates
    _build_context = build_context
    story_arc_catalog_routes.configure_story_arc_catalog_routes(
        get_templates=get_templates, build_context=build_context
    )


def _templates() -> Jinja2Templates:
    if _get_templates is None:
        raise RuntimeError("story arc routes have not been configured with templates")
    return _get_templates()


def _ctx(request: Request, user: object | None = None, **kwargs: object) -> dict[str, object]:
    if _build_context is None:
        raise RuntimeError("story arc routes have not been configured with a context builder")
    context: Mapping[str, object] = _build_context(request, user, **kwargs)
    return dict(context)


def _redirect(request: Request, url: str) -> Response:
    """Redirect both progressive-enhancement and plain form submissions."""
    if request.headers.get("HX-Request"):
        return Response(status_code=204, headers={"HX-Redirect": url})
    # All callers use fixed local routes with integer IDs; _detail_url and
    # _list_url encode query values so they cannot replace the destination.
    # codeql[py/url-redirection]
    return RedirectResponse(url=url, status_code=303)


def _detail_url(
    story_arc_id: int,
    *,
    notice: str | None = None,
    error: str | None = None,
    page: int | None = None,
    per_page: int | None = None,
    placement_page: int | None = None,
) -> str:
    params: list[tuple[str, str | int]] = []
    if page is not None:
        params.append(("page", page))
    if per_page is not None:
        params.append(("per_page", per_page))
    if placement_page is not None:
        params.append(("placement_page", placement_page))
    if error is not None:
        params.append(("error", error))
    if notice is not None:
        params.append(("notice", notice))
    query = urlencode(params)
    return f"/story-arcs/{story_arc_id}" + (f"?{query}" if query else "")


def _list_url(*, error: str | None = None) -> str:
    return f"/story-arcs?{urlencode({'error': error})}" if error is not None else "/story-arcs"


def _add_url(*, error: str | None = None) -> str:
    return (
        f"/story-arcs/add?{urlencode({'error': error})}" if error is not None else "/story-arcs/add"
    )


def _error_code(
    exc: StoryArcServiceError | StoryArcPlacementIntegrationError | IntegrityError,
) -> str:
    if isinstance(exc, StoryArcManualEditingDisabledError):
        return "provider-managed"
    if isinstance(exc, StoryArcProviderIdentityError):
        return "provider-identity"
    if isinstance(exc, (StoryArcConflictError, IntegrityError)):
        return "conflict"
    if isinstance(exc, StoryArcNotFoundError):
        return "not-found"
    if isinstance(exc, StoryArcPlacementIntegrationError):
        return "placement"
    return "validation"


def _optional_issue_id(value: str) -> int | None:
    """Parse a browser's blank optional number field without turning it into a 422."""
    text = value.strip()
    if not text:
        return None
    try:
        issue_id = int(text)
    except ValueError as exc:
        raise StoryArcValidationError("Issue ID must be a positive integer") from exc
    if issue_id < 1:
        raise StoryArcValidationError("Issue ID must be a positive integer")
    return issue_id


def resolve_story_arc_view(request: Request, view_mode: str | None) -> str:
    """Resolve the active registry view from the query or saved preference."""
    if view_mode in _STORY_ARC_VIEW_MODES:
        return view_mode
    cookie_view = request.cookies.get("story_arc_view")
    return cookie_view if cookie_view in _STORY_ARC_VIEW_MODES else "list"


def _placement_policy_input(
    *,
    mode: str,
    target_library_root_id: str,
    destination_root: str,
    folder_template: str,
    file_template: str,
    symlink_style: str,
    synchronize: bool,
) -> StoryArcPlacementPolicyInput:
    """Normalize browser blanks while keeping the complete policy explicit."""
    try:
        policy_mode = StoryArcPlacementPolicyMode(mode)
    except ValueError as exc:
        raise StoryArcPlacementIntegrationError(
            "unsupported_mode",
            "Unsupported Story Arc placement mode",
        ) from exc
    root_id = _optional_issue_id(target_library_root_id)
    destination = destination_root.strip() or None
    style = symlink_style.strip() or None
    if policy_mode is StoryArcPlacementPolicyMode.LOGICAL:
        root_id = None
        destination = None
        style = None
        synchronize = False
    elif policy_mode is not StoryArcPlacementPolicyMode.SYMLINK:
        style = None
    return StoryArcPlacementPolicyInput(
        mode=policy_mode,
        target_library_root_id=root_id,
        destination_root=destination,
        folder_template=folder_template,
        file_template=file_template,
        symlink_style=style,
        synchronize=synchronize,
    )


async def _render_story_arc_detail(
    *,
    story_arc_id: int,
    request: Request,
    username: str,
    user_id: int,
    session: DbSession,
    page: int,
    per_page: int,
    placement_page: int,
    notice_message: str = "",
    error_message: str = "",
    placement_proposal: StoryArcPlacementPolicyInput | None = None,
    review_member: int | None = None,
    placement_message: str = "",
    reorder_preview: StoryArcReorderPreview | None = None,
    reorder_message: str = "",
) -> Response:
    if reorder_preview is None:
        try:
            reorder_preview = await _managed_reorder_service.load_pending_preview(
                session,
                story_arc_id,
            )
        except StoryArcManagedReorderError:
            # A malformed/incomplete journal is still important recovery truth
            # even when it cannot safely mint a confirmation form.
            error_message = error_message or _ERROR_MESSAGES["reorder-recovery"]
    detail = await load_story_arc_detail(
        session,
        story_arc_id=story_arc_id,
        page=page,
        per_page=per_page,
        user_id=user_id,
    )
    if detail is None:
        raise HTTPException(status_code=404, detail="Story arc not found")
    placement_ui = (
        await load_story_arc_placement_context(
            session, story_arc_id=story_arc_id, page=placement_page, proposal=placement_proposal
        )
        if placement_proposal is not None
        else None
    )
    placement_policy = (
        placement_ui.policy
        if placement_ui is not None
        else await load_story_arc_placement_policy_view(session, story_arc_id)
    )
    context = _ctx(
        request,
        _StoryArcTemplateUser(username=username),
        story_arc=detail,
        review_member=review_member,
        arc_read_action=(
            await load_arc_read_action(session, user_id=user_id, arc_id=story_arc_id)
            if get_settings().reader_enabled
            else None
        ),
        placement_ui=placement_ui,
        placement_trash_enabled=placement_ui is not None
        and await resolve_configured_utility_trash_dir(session) is not None,
        placement_policy=placement_policy,
        pagination_base_url=f"/story-arcs/{story_arc_id}?{urlencode({'per_page': per_page})}",
        placement_pagination_base_url=(
            f"/story-arcs/{story_arc_id}?{urlencode({'page': page, 'per_page': per_page})}"
        ),
        notice_message=notice_message,
        error_message=error_message,
        placement_message=placement_message,
        reorder_preview=reorder_preview,
        reorder_message=reorder_message,
        show_placement_diagnostics=placement_proposal is not None,
        file_sync=await load_story_arc_file_sync_status(session, story_arc_id),
    )
    return _templates().TemplateResponse(request, "pages/story_arc_detail.html", context)


async def _file_sync_response(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
    story_arc_id: int,
    *,
    message: str = "",
    success: bool = False,
) -> Response:
    try:
        status = await load_story_arc_file_sync_status(session, story_arc_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail="Story arc not found") from exc
    return _templates().TemplateResponse(
        request,
        "partials/story_arc_file_sync.html",
        _ctx(
            request,
            user,
            file_sync=status,
            file_sync_message=message,
            file_sync_success=success,
            file_sync_oob=True,
        ),
    )


@router.get("/story-arcs/{story_arc_id}/file-sync", include_in_schema=False)
async def story_arc_file_sync_status(
    story_arc_id: int,
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Refresh only the small arc-file status surface, without filesystem inspection."""
    return await _file_sync_response(request, user, session, story_arc_id)


@router.post("/story-arcs/{story_arc_id}/file-sync/retry", include_in_schema=False)
async def story_arc_file_sync_retry(
    story_arc_id: int,
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
    expected_revision: Annotated[int, Form(ge=1)],
) -> Response:
    """Recheck saved destination access and queue current failures in the background."""
    try:
        count = await retry_story_arc_files(
            session,
            story_arc_id,
            expected_revision=expected_revision,
        )
        await session.commit()
    except NotFoundError as exc:
        await session.rollback()
        raise HTTPException(status_code=404, detail="Story arc not found") from exc
    except (ValidationError, StoryArcPlacementIntegrationError) as exc:
        await session.rollback()
        return await _file_sync_response(request, user, session, story_arc_id, message=str(exc))
    request_story_arc_sync_now()
    return await _file_sync_response(
        request,
        user,
        session,
        story_arc_id,
        message=f"{count} files queued for recheck. Original library files stay unchanged.",
        success=True,
    )


@router.get("/story-arcs/{story_arc_id}/file-sync/{work_id}/replacement", include_in_schema=False)
async def story_arc_copy_preview(
    story_arc_id: int,
    work_id: int,
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
) -> Response:
    review = None
    message = ""
    try:
        member = await changed_copy_member(session, story_arc_id, work_id)
        review = await _placement_service.preview_changed_copy(session, story_arc_id, member)
    except (StoryArcPlacementIntegrationError, ValidationError) as exc:
        await session.rollback()
        message = str(exc)
    return _templates().TemplateResponse(
        request,
        "partials/story_arc_copy_review.html",
        _ctx(request, user, review=review, message=message, arc_id=story_arc_id, work_id=work_id),
    )


@router.post("/story-arcs/{story_arc_id}/file-sync/{work_id}/replacement", include_in_schema=False)
async def story_arc_copy_replace(
    story_arc_id: int,
    work_id: int,
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    preview_token: Annotated[str, Form(min_length=1, max_length=1024)],
    decision: Annotated[Literal["keep", "replace"], Form()],
) -> Response:
    try:
        member = await changed_copy_member(session, story_arc_id, work_id)
        await _placement_service.resolve_changed_copy(
            session, story_arc_id, member, preview_token, keep=decision == "keep"
        )
        await finish_changed_copy_work(session, story_arc_id, work_id, kept=decision == "keep")
    except (StoryArcPlacementIntegrationError, ValidationError) as exc:
        await session.rollback()
        return await _file_sync_response(request, user, session, story_arc_id, message=str(exc))
    return await _file_sync_response(
        request,
        user,
        session,
        story_arc_id,
        success=True,
        message=(
            "Current arc copy kept. Neither file was changed."
            if decision == "keep"
            else "Arc copy replaced. The old copy is in Trash; the library original is unchanged."
        ),
    )


async def _nested_memberships(
    session: DbSession,
    *,
    story_arc_id: int,
    membership_id: int,
) -> tuple[list[IssueStoryArc], int]:
    """Load stable order and reject cross-arc nested mutations."""
    memberships = await _story_arc_service.list_memberships(session, story_arc_id)
    for index, membership in enumerate(memberships):
        if membership.id == membership_id:
            return memberships, index
    raise StoryArcNotFoundError(f"Story-arc membership {membership_id} was not found")


async def _bounded_nested_membership(
    session: DbSession,
    *,
    story_arc_id: int,
    membership_id: int,
) -> IssueStoryArc:
    """Load one membership while rejecting cross-arc nested access."""
    membership = await session.scalar(
        select(IssueStoryArc).where(
            IssueStoryArc.id == membership_id,
            IssueStoryArc.story_arc_id == story_arc_id,
        )
    )
    if membership is None:
        raise HTTPException(status_code=404, detail="Story arc entry not found")
    return membership


@router.get("/story-arcs", response_class=HTMLResponse, include_in_schema=False)
async def story_arc_list(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
    q: Annotated[str | None, Query(max_length=500)] = None,
    lifecycle: Annotated[str | None, Query(max_length=20)] = None,
    monitored: Annotated[str | None, Query(max_length=5)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    per_page: Annotated[int, Query(ge=1, le=100)] = 25,
    view_mode: str | None = Query(None),
    error: str | None = Query(None),
) -> Response:
    """Render a bounded, searchable Story Arc registry."""
    active_view = resolve_story_arc_view(request, view_mode)
    lifecycle_value = (
        StoryArcLifecycle(lifecycle)
        if lifecycle in {item.value for item in StoryArcLifecycle}
        else None
    )
    monitored_value = monitored == "true" if monitored in {"true", "false"} else None
    result = await load_story_arc_list_page(
        session,
        q=q,
        lifecycle=lifecycle_value,
        monitored=monitored_value,
        page=page,
        per_page=per_page,
        user_id=user.id,
    )
    base_params: list[tuple[str, str | int]] = [
        ("per_page", per_page),
        ("view_mode", active_view),
    ]
    if q is not None and q.strip():
        base_params.append(("q", q.strip()))
    if lifecycle_value is not None:
        base_params.append(("lifecycle", lifecycle_value.value))
    if monitored_value is not None:
        base_params.append(("monitored", str(monitored_value).lower()))
    context = _ctx(
        request,
        user,
        story_arc_page=result,
        arc_deleted=request.query_params.get("notice") == "arc-deleted",
        query=q or "",
        lifecycle_filter=lifecycle_value.value if lifecycle_value is not None else "",
        monitored_filter=(str(monitored_value).lower() if monitored_value is not None else ""),
        active_view=active_view,
        pagination_base_url=f"/story-arcs?{urlencode(base_params)}",
        error_message=_ERROR_MESSAGES.get(error or "", ""),
    )
    template = (
        "partials/story_arc_results_bundle.html"
        if request.headers.get("HX-Request")
        else "pages/story_arcs.html"
    )
    response = _templates().TemplateResponse(request, template, context)
    if view_mode in _STORY_ARC_VIEW_MODES:
        response.set_cookie(
            "story_arc_view",
            active_view,
            max_age=31_536_000,
            path="/",
            samesite="lax",
        )
    return response


@router.get("/story-arcs/add", response_class=HTMLResponse, include_in_schema=False)
async def story_arc_add(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
    q: Annotated[str, Query(max_length=200)] = "",
    page: Annotated[int, Query(ge=1, le=100)] = 1,
    error: str | None = Query(None),
    source: Annotated[MetadataSource | Literal[""], Query()] = "",
) -> Response:
    """Render provider-first Story Arc discovery on its own add page."""
    template_user = _StoryArcTemplateUser(username=user.username)
    manual_create_enabled = get_settings().story_arc_manual_create_enabled
    search_context = await arc_search_context(
        request,
        session,
        q=q,
        page=page,
        source=source or None,
        base_url="/story-arcs/add",
    )
    search_context["error_message"] = _ERROR_MESSAGES.get(error or "", "") or str(
        search_context["error_message"]
    )
    context = _ctx(
        request,
        template_user,
        **search_context,
        arc_file_defaults=await load_story_arc_file_defaults(session),
        story_arc_manual_create_enabled=manual_create_enabled,
    )
    template = (
        "partials/story_arc_add_results_bundle.html"
        if request.headers.get("HX-Request")
        and request.headers.get("HX-History-Restore-Request") != "true"
        else "pages/story_arc_add.html"
    )
    return _templates().TemplateResponse(request, template, context)


@router.get("/htmx/story-arcs/local-preview", response_class=HTMLResponse, include_in_schema=False)
async def local_story_arc_preview(
    request: Request,
    _user: AuthenticatedUser,
    session: DbSession,
    q: Annotated[str, Query(min_length=2, max_length=200)],
) -> Response:
    context = await arc_search_context(
        request,
        session,
        q=q,
        page=1,
        source=MetadataSource.GCD_LOCAL,
        base_url="/story-arcs/add",
        pending_local=True,
    )
    return _templates().TemplateResponse(request, "partials/story_arc_local_matches.html", context)


@router.post("/story-arcs", include_in_schema=False)
async def story_arc_create(
    request: Request,
    _user: AuthenticatedUser,
    session: DbSession,
    name: str = Form(""),
    description: str = Form(""),
    monitored: bool = Form(False),
    search_missing: bool = Form(False),
    include_upcoming: bool = Form(False),
    file_defaults_fingerprint: Annotated[str, Form(max_length=128)] = "",
) -> Response:
    """Create an empty arc with a snapshot of the global, source-preserving defaults."""
    if not get_settings().story_arc_manual_create_enabled:
        raise HTTPException(status_code=404, detail="Not found")
    try:
        defaults = await load_story_arc_file_defaults(session)
        if file_defaults_fingerprint and file_defaults_fingerprint != defaults.fingerprint:
            raise StoryArcValidationError("Story Arc file defaults changed. Review them again.")
        proposal = defaults.proposal()
        # Validate before creating anything, so an invalid destination cannot leave an arc behind.
        policy = await validate_story_arc_placement_policy_input(session, proposal, revision=1)
        arc = await _story_arc_service.create(
            session,
            name=name,
            description=description.strip() or None,
            monitored=monitored,
            search_missing=search_missing,
            include_upcoming=include_upcoming,
            source_kind=StoryArcSourceKind.PULLBOX,
        )
        story_arc_id = arc.id
        arc.target_library_root_id = policy.target_library_root_id
        arc.policy_snapshot = policy.snapshot
        arc.policy_schema_version = STORY_ARC_PLACEMENT_POLICY_SCHEMA_VERSION
        arc.sync_enabled = policy.synchronize
        await session.commit()
    except (StoryArcServiceError, StoryArcPlacementIntegrationError, IntegrityError) as exc:
        await session.rollback()
        return _redirect(request, _add_url(error=_error_code(exc)))
    return _redirect(request, _detail_url(story_arc_id, notice="created"))


@router.head("/story-arcs/{story_arc_id}", include_in_schema=False)
async def check_story_arc_return(
    story_arc_id: int, _user: AuthenticatedUser, session: DbSession
) -> Response:
    """Check a reader return link without loading files, members, or their counts."""
    exists = await reader_arc_exists(session, story_arc_id)
    return Response(
        status_code=204 if exists else 404,
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/story-arcs/{story_arc_id}", response_class=HTMLResponse, include_in_schema=False)
async def story_arc_detail(
    story_arc_id: int,
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
    page: Annotated[int, Query(ge=1)] = 1,
    per_page: Annotated[int, Query(ge=1, le=100)] = 25,
    placement_page: Annotated[int, Query(ge=1)] = 1,
    review_member: Annotated[int | None, Query(gt=0)] = None,
    notice: str | None = Query(None),
    error: str | None = Query(None),
) -> Response:
    """Render arc metadata and one ordered, bounded membership page."""
    return await _render_story_arc_detail(
        story_arc_id=story_arc_id,
        request=request,
        username=user.username,
        user_id=user.id,
        session=session,
        page=page,
        per_page=per_page,
        placement_page=placement_page,
        review_member=review_member,
        notice_message=_NOTICE_MESSAGES.get(notice or "", ""),
        error_message=_ERROR_MESSAGES.get(error or "", ""),
    )


@router.post(
    "/story-arcs/{story_arc_id}/placement-policy/preview",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def story_arc_placement_policy_preview(
    story_arc_id: int,
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
    expected_revision: Annotated[int, Form(ge=1)],
    mode: Annotated[str, Form(max_length=50)],
    target_library_root_id: str = Form(""),
    destination_root: Annotated[str, Form(max_length=1000)] = "",
    folder_template: Annotated[str, Form(max_length=1024)] = DEFAULT_STORY_ARC_FOLDER_TEMPLATE,
    file_template: Annotated[str, Form(max_length=1024)] = DEFAULT_STORY_ARC_FILE_TEMPLATE,
    symlink_style: Annotated[str, Form(max_length=50)] = "",
    synchronize: bool = Form(False),
) -> Response:
    """Render a bounded candidate preview without persisting policy or files."""
    del expected_revision  # Preview is deliberately write-free; save enforces the revision.
    try:
        proposal = _placement_policy_input(
            mode=mode,
            target_library_root_id=target_library_root_id,
            destination_root=destination_root,
            folder_template=folder_template,
            file_template=file_template,
            symlink_style=symlink_style,
            synchronize=synchronize,
        )
        return await _render_story_arc_detail(
            story_arc_id=story_arc_id,
            request=request,
            username=user.username,
            user_id=user.id,
            session=session,
            page=1,
            per_page=25,
            placement_page=1,
            placement_proposal=proposal,
            placement_message="Preview only — no policy or files were changed.",
        )
    except (StoryArcPlacementIntegrationError, StoryArcValidationError) as exc:
        await session.rollback()
        return await _render_story_arc_detail(
            story_arc_id=story_arc_id,
            request=request,
            username=user.username,
            user_id=user.id,
            session=session,
            page=1,
            per_page=25,
            placement_page=1,
            placement_message=str(exc),
        )


@router.post("/story-arcs/{story_arc_id}/placement-policy", include_in_schema=False)
async def story_arc_placement_policy_update(
    story_arc_id: int,
    request: Request,
    _user: AuthenticatedUser,
    session: DbSession,
    expected_revision: Annotated[int, Form(ge=1)],
    mode: Annotated[str, Form(max_length=50)],
    target_library_root_id: str = Form(""),
    destination_root: Annotated[str, Form(max_length=1000)] = "",
    folder_template: Annotated[str, Form(max_length=1024)] = DEFAULT_STORY_ARC_FOLDER_TEMPLATE,
    file_template: Annotated[str, Form(max_length=1024)] = DEFAULT_STORY_ARC_FILE_TEMPLATE,
    symlink_style: Annotated[str, Form(max_length=50)] = "",
    synchronize: bool = Form(False),
) -> Response:
    """Freeze one complete policy using the arc revision shown by the form."""
    try:
        await _placement_service.update_policy(
            session,
            story_arc_id,
            expected_revision=expected_revision,
            proposal=_placement_policy_input(
                mode=mode,
                target_library_root_id=target_library_root_id,
                destination_root=destination_root,
                folder_template=folder_template,
                file_template=file_template,
                symlink_style=symlink_style,
                synchronize=synchronize,
            ),
        )
    except (StoryArcPlacementIntegrationError, StoryArcValidationError, IntegrityError):
        await session.rollback()
        return _redirect(request, _detail_url(story_arc_id, error="placement"))
    return _redirect(
        request,
        _detail_url(story_arc_id, notice="placement-policy-updated"),
    )


@router.post(
    "/story-arcs/{story_arc_id}/memberships/{membership_id}/placement-sync",
    include_in_schema=False,
)
async def story_arc_placement_sync(
    story_arc_id: int,
    membership_id: int,
    request: Request,
    _user: AuthenticatedUser,
    session: DbSession,
    adopt_identical_existing: bool = Form(False),
) -> Response:
    """Synchronize one preview row without changing its canonical file."""
    try:
        await _placement_service.sync_membership(
            session,
            story_arc_id,
            membership_id,
            adopt_identical_existing=adopt_identical_existing,
        )
    except StoryArcPlacementIntegrationError:
        await session.rollback()
        return _redirect(request, _detail_url(story_arc_id, error="placement"))
    return _redirect(request, _detail_url(story_arc_id, notice="placement-synchronized"))


@router.post(
    "/story-arcs/{story_arc_id}/placements/{placement_id}/retry",
    include_in_schema=False,
)
async def story_arc_placement_retry(
    story_arc_id: int,
    placement_id: int,
    request: Request,
    _user: AuthenticatedUser,
    session: DbSession,
    adopt_identical_existing: bool = Form(False),
) -> Response:
    """Retry one durable placement while preserving referenced ownership."""
    try:
        await _placement_service.retry_placement(
            session,
            story_arc_id,
            placement_id,
            adopt_identical_existing=adopt_identical_existing,
        )
    except StoryArcPlacementIntegrationError:
        await session.rollback()
        return _redirect(request, _detail_url(story_arc_id, error="placement"))
    return _redirect(request, _detail_url(story_arc_id, notice="placement-retried"))


@router.post(
    "/story-arcs/{story_arc_id}/placements/{placement_id}/repair",
    include_in_schema=False,
)
async def story_arc_placement_repair(
    story_arc_id: int,
    placement_id: int,
    request: Request,
    _user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Repair only a Pullbox-managed placement with durable ownership evidence."""
    try:
        await _placement_service.repair_placement(session, story_arc_id, placement_id)
    except StoryArcPlacementIntegrationError:
        await session.rollback()
        return _redirect(request, _detail_url(story_arc_id, error="placement"))
    return _redirect(request, _detail_url(story_arc_id, notice="placement-repaired"))


@router.post(
    "/story-arcs/{story_arc_id}/placements/{placement_id}/remove",
    include_in_schema=False,
)
async def story_arc_placement_remove(
    story_arc_id: int,
    placement_id: int,
    request: Request,
    _user: AuthenticatedUser,
    session: DbSession,
    confirm_managed_artifact_removal: bool = Form(False),
    expected_trash_enabled: bool | None = Form(None),
) -> Response:
    """Remove managed artifacts or forget references under ownership safeguards."""
    try:
        removed = await _placement_service.remove_placement(
            session,
            story_arc_id,
            placement_id,
            confirm_managed_artifact_removal=confirm_managed_artifact_removal,
            expected_trash_enabled=expected_trash_enabled,
        )
    except StoryArcPlacementIntegrationError as exc:
        await session.rollback()
        error = {
            "trash_policy_changed": "placement-trash-changed",
            "trash_unavailable": "placement-trash",
            "placement_registered_as_library_file": "placement-protect-library",
            "placement_import_protected": "placement-protect-import",
            "placement_root_changed": "placement-protect-root",
            "target_library_root_unavailable": "placement-protect-root",
            "destination_root_unavailable": "placement-protect-root",
            "destination_root_outside_library_root": "placement-protect-root",
        }.get(exc.code, "placement")
        return _redirect(request, _detail_url(story_arc_id, error=error))
    notice = (
        "placement-reference-forgotten"
        if removed.referenced_artifact_preserved
        else "placement-managed-removed"
    )
    if removed.trash_path is not None:
        notice = "placement-trashed"
    return _redirect(request, _detail_url(story_arc_id, notice=notice))


@router.post("/story-arcs/{story_arc_id}/monitor", include_in_schema=False)
async def story_arc_monitor(
    story_arc_id: int,
    request: Request,
    _user: AuthenticatedUser,
    session: DbSession,
    expected_revision: Annotated[int, Form(ge=1)],
    monitored: bool = Form(False),
) -> Response:
    """Change monitoring without editing metadata, storage, or parent series."""
    try:
        await _story_arc_service.update(
            session,
            story_arc_id,
            expected_revision=expected_revision,
            monitored=monitored,
        )
        await session.commit()
    except (StoryArcServiceError, IntegrityError) as exc:
        await session.rollback()
        return _redirect(
            request,
            _detail_url(story_arc_id, error=_error_code(exc)),
        )
    return _redirect(request, _detail_url(story_arc_id, notice="updated"))


@router.post("/story-arcs/{story_arc_id}/search", include_in_schema=False)
async def story_arc_search(
    story_arc_id: int, request: Request, _user: AuthenticatedUser, session: DbSession
) -> Response:
    """Use the shared acquisition flow, scoped to this arc's eligible canonical issues."""
    from pullbox.tasks.story_arc_search_task import schedule_story_arc_search

    arc = await session.get(StoryArc, story_arc_id)
    if arc is None or arc.lifecycle is not StoryArcLifecycle.ACTIVE:
        raise HTTPException(status_code=404, detail="Active story arc not found")
    if not (await load_story_arc_search_eligible_counts(session, [story_arc_id])).get(story_arc_id):
        return _redirect(request, _detail_url(story_arc_id, notice="no-searchable"))
    await session.commit()
    started = schedule_story_arc_search(story_arc_id, manual=True)
    return _redirect(
        request, _detail_url(story_arc_id, notice="search-started" if started else "search-running")
    )


@router.post("/story-arcs/{story_arc_id}/memberships", include_in_schema=False)
async def story_arc_add_membership(
    story_arc_id: int,
    request: Request,
    _user: AuthenticatedUser,
    session: DbSession,
    sequence_number: Annotated[int, Form(ge=0)],
    issue_id: str = Form(""),
    source_issue_number_text: Annotated[str | None, Form(max_length=320)] = None,
) -> Response:
    """Add one resolved or unresolved logical membership."""
    try:
        arc = await session.get(StoryArc, story_arc_id)
        if arc is None:
            raise StoryArcNotFoundError("Story arc not found")
        require_manual_arc_edit(arc)
        await _story_arc_service.add_membership(
            session,
            story_arc_id,
            issue_id=_optional_issue_id(issue_id),
            sequence_number=sequence_number,
            source_issue_number_text=(
                source_issue_number_text.strip() if source_issue_number_text else None
            ),
            source_kind=StoryArcSourceKind.PULLBOX,
        )
        await session.commit()
    except (StoryArcServiceError, IntegrityError) as exc:
        await session.rollback()
        return _redirect(request, _detail_url(story_arc_id, error=_error_code(exc)))
    return _redirect(request, _detail_url(story_arc_id, notice="membership-added"))


@router.post(
    "/story-arcs/{story_arc_id}/memberships/{membership_id}/move",
    include_in_schema=False,
)
async def story_arc_move_membership(
    story_arc_id: int,
    membership_id: int,
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
    direction: Annotated[Literal["up", "down"], Form()],
    expected_revision: Annotated[int, Form(ge=1)],
    return_page: Annotated[int | None, Form(ge=1)] = None,
    return_per_page: Annotated[int | None, Form(ge=1, le=100)] = None,
    preview_token: Annotated[str, Form(max_length=200_000)] = "",
) -> Response:
    """Apply a chevron move through the same durable, source-preserving plan."""
    username, user_id = user.username, user.id
    inline = request.headers.get("HX-Target") == "story-arc-detail-page"
    notice, error = "", ""
    page, per_page = return_page or 1, return_per_page or 25
    try:
        if not preview_token:
            preview = await _managed_reorder_service.preview_adjacent_move(
                session,
                story_arc_id,
                membership_id,
                direction=direction,
                expected_revision=expected_revision,
            )
            preview_token = preview.preview_token
        await _managed_reorder_service.confirm_adjacent_move(
            session,
            story_arc_id=story_arc_id,
            membership_id=membership_id,
            direction=direction,
            expected_revision=expected_revision,
            preview_token=preview_token,
        )
        notice = f"moved-{direction}"
        # Follow the moved member across a pagination boundary using saved order,
        # not a client-supplied row number or potentially sparse sequence value.
        ranked = (
            select(
                IssueStoryArc.id,
                func.row_number()
                .over(
                    order_by=(
                        IssueStoryArc.sequence_number,
                        IssueStoryArc.source_ordinal,
                        IssueStoryArc.id,
                    )
                )
                .label("position"),
            )
            .where(IssueStoryArc.story_arc_id == story_arc_id)
            .subquery()
        )
        position = await session.scalar(
            select(ranked.c.position).where(ranked.c.id == membership_id)
        )
        if position is not None:
            page = (int(position) - 1) // per_page + 1
    except StoryArcManagedReorderError as exc:
        await session.rollback()
        if exc.code in {"already_first", "already_last"}:
            notice = exc.code.replace("_", "-")
        else:
            error = (
                "conflict"
                if exc.category == "conflict"
                else "not-found"
                if exc.category == "not_found"
                else "reorder-recovery"
                if exc.category == "recovery"
                else "reorder"
            )
    except IntegrityError:
        await session.rollback()
        error = "conflict"

    url = _detail_url(
        story_arc_id,
        notice=notice or None,
        error=error or None,
        page=page if inline or return_page is not None or return_per_page is not None else None,
        per_page=per_page if inline or return_per_page is not None else None,
    )
    if not inline:
        return _redirect(request, url)
    response = await _render_story_arc_detail(
        story_arc_id=story_arc_id,
        request=request,
        username=username,
        user_id=user_id,
        session=session,
        page=page,
        per_page=per_page,
        placement_page=1,
        error_message=_ERROR_MESSAGES.get(error, ""),
        reorder_message=_NOTICE_MESSAGES.get(notice, ""),
    )
    response.headers["HX-Replace-Url"] = _detail_url(story_arc_id, page=page, per_page=per_page)
    response.headers["HX-Trigger-After-Settle"] = json.dumps(
        {
            "story-arc-reordered": {
                "membershipId": membership_id,
                "direction": direction,
                "pageChanged": page != (return_page or 1),
            }
        }
    )
    return response


@router.post(
    "/story-arcs/{story_arc_id}/memberships/{membership_id}/resolve",
    include_in_schema=False,
)
async def story_arc_resolve_membership(
    story_arc_id: int,
    membership_id: int,
    request: Request,
    _user: AuthenticatedUser,
    session: DbSession,
    issue_id: Annotated[int, Form(ge=1)],
    return_page: Annotated[int | None, Form(ge=1)] = None,
    return_per_page: Annotated[int | None, Form(ge=1, le=100)] = None,
) -> Response:
    """Resolve one entry to an existing canonical issue record."""
    try:
        await _nested_memberships(
            session,
            story_arc_id=story_arc_id,
            membership_id=membership_id,
        )
        await _story_arc_service.resolve_membership(session, membership_id, issue_id=issue_id)
        await session.commit()
    except (StoryArcServiceError, IntegrityError) as exc:
        await session.rollback()
        return _redirect(
            request,
            _detail_url(
                story_arc_id,
                error=_error_code(exc),
                page=return_page,
                per_page=return_per_page,
            ),
        )
    return _redirect(
        request,
        _detail_url(
            story_arc_id,
            notice="resolved",
            page=return_page,
            per_page=return_per_page,
        ),
    )


async def _chapter_positions(
    session: DbSession, story_arc_id: int, ids: set[int]
) -> dict[int, int]:
    ranked = (
        select(
            IssueStoryArc.id,
            func.row_number()
            .over(
                order_by=(
                    IssueStoryArc.sequence_number,
                    IssueStoryArc.source_ordinal,
                    IssueStoryArc.id,
                )
            )
            .label("position"),
        )
        .where(IssueStoryArc.story_arc_id == story_arc_id)
        .subquery()
    )
    return {
        mid: position
        for mid, position in await session.execute(
            select(ranked.c.id, ranked.c.position).where(ranked.c.id.in_(ids))
        )
    }


@router.get(
    "/story-arcs/{story_arc_id}/memberships/{membership_id}/exact-matches",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def story_arc_exact_matches(
    story_arc_id: int,
    membership_id: int,
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
    changed: bool = False,
    per_page: Annotated[int, Query(ge=1, le=100)] = 25,
) -> Response:
    member = await _bounded_nested_membership(
        session, story_arc_id=story_arc_id, membership_id=membership_id
    )
    if request.headers.get("HX-Request") != "true" or request.headers.get("HX-Boosted") == "true":
        positions = await _chapter_positions(session, story_arc_id, {membership_id})
        page = (positions.get(membership_id, 1) - 1) // per_page + 1
        url = _detail_url(
            story_arc_id,
            page=page,
            per_page=per_page,
            error="chapter-matches-changed" if changed else None,
        )
        return _redirect(
            request, f"{url}&review_member={membership_id}#story-arc-membership-{membership_id}"
        )
    arc = await session.get(StoryArc, story_arc_id)
    if arc is None:
        raise HTTPException(status_code=404, detail="Story arc not found")
    preview = (
        await preview_chapters(session, member, arc.revision)
        if arc.lifecycle == StoryArcLifecycle.ACTIVE
        else None
    )
    return _templates().TemplateResponse(
        request,
        "partials/story_arc_chapter_matches.html",
        _ctx(
            request,
            user,
            arc=arc,
            member=member,
            per_page=per_page,
            positions=await _chapter_positions(
                session, story_arc_id, {m.member_id for m in preview.matches}
            )
            if preview and preview.matches
            else {},
            preview=preview,
            add_query=urlencode(
                {
                    "q": member.source_series_name or "",
                    "arc_id": arc.id,
                    "chapter_id": member.id,
                    **(
                        {"source": "metron_api"}
                        if (member.evidence or {}).get("provider") == "metron"
                        else {}
                    ),
                }
            ),
        ),
        headers={"Cache-Control": "private, no-store"},
    )


@router.post(
    "/story-arcs/{story_arc_id}/memberships/{membership_id}/exact-matches", include_in_schema=False
)
async def story_arc_confirm_exact_matches(
    story_arc_id: int,
    membership_id: int,
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
    revision: Annotated[int, Form(ge=1)],
    fingerprint: Annotated[str, Form(pattern=r"^[a-f0-9]{64}$")],
    per_page: Annotated[int, Form(ge=1, le=100)] = 25,
) -> Response:
    username, user_id = user.username, user.id
    changed = False
    await _bounded_nested_membership(
        session, story_arc_id=story_arc_id, membership_id=membership_id
    )
    try:
        await _story_arc_service.confirm_chapter_matches(
            session, story_arc_id, membership_id, revision=revision, fingerprint=fingerprint
        )
        await session.commit()
    except (StoryArcServiceError, IntegrityError):
        await session.rollback()
        changed = True
    positions = await _chapter_positions(session, story_arc_id, {membership_id})
    page = (positions.get(membership_id, 1) - 1) // per_page + 1
    if request.headers.get("HX-Request") == "true":
        response = await _render_story_arc_detail(
            story_arc_id=story_arc_id,
            request=request,
            username=username,
            user_id=user_id,
            session=session,
            page=page,
            per_page=per_page,
            placement_page=1,
            review_member=membership_id,
            notice_message="" if changed else _NOTICE_MESSAGES["chapters-linked"],
            error_message=_ERROR_MESSAGES["chapter-matches-changed"] if changed else "",
        )
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["HX-Trigger-After-Settle"] = json.dumps(
            {"chapter-links-checked": {"membershipId": membership_id}}
        )
        return response
    if changed:
        return _redirect(
            request,
            f"/story-arcs/{story_arc_id}/memberships/{membership_id}/exact-matches?changed=1&per_page={per_page}",
        )
    url = _detail_url(story_arc_id, notice="chapters-linked", page=page, per_page=per_page)
    return _redirect(request, f"{url}#story-arc-membership-{membership_id}")


@router.get(
    "/story-arcs/{story_arc_id}/memberships/{membership_id}/local-issues",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def story_arc_local_issue_search(
    story_arc_id: int,
    membership_id: int,
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
    q: Annotated[str, Query(min_length=1, max_length=500)],
    return_page: Annotated[int, Query(ge=1)] = 1,
    return_per_page: Annotated[int, Query(ge=1, le=100)] = 25,
) -> Response:
    """Return a bounded, provider-free local issue picker for one entry."""
    membership = await _bounded_nested_membership(
        session,
        story_arc_id=story_arc_id,
        membership_id=membership_id,
    )
    result = await search_story_arc_local_issues(
        session,
        query=q,
        source_series_name=membership.source_series_name,
        source_issue_number_text=membership.source_issue_number_text,
    )
    return _templates().TemplateResponse(
        request,
        "partials/story_arc_local_issue_results.html",
        _ctx(
            request,
            user,
            story_arc_id=story_arc_id,
            membership_id=membership_id,
            result=result,
            return_page=return_page,
            return_per_page=return_per_page,
        ),
    )


@router.post(
    "/story-arcs/{story_arc_id}/memberships/{membership_id}/remove",
    include_in_schema=False,
)
async def story_arc_remove_membership(
    story_arc_id: int,
    membership_id: int,
    request: Request,
    _user: AuthenticatedUser,
    session: DbSession,
    return_page: Annotated[int | None, Form(ge=1)] = None,
    return_per_page: Annotated[int | None, Form(ge=1, le=100)] = None,
) -> Response:
    """Remove an association while preserving its canonical issue and file."""
    try:
        await _bounded_nested_membership(
            session,
            story_arc_id=story_arc_id,
            membership_id=membership_id,
        )
        arc = await session.get(StoryArc, story_arc_id)
        if arc is None:
            raise StoryArcNotFoundError("Story arc not found")
        require_manual_arc_edit(arc)
        await _story_arc_service.remove_membership(session, membership_id)
        await session.commit()
    except (StoryArcServiceError, IntegrityError) as exc:
        await session.rollback()
        return _redirect(
            request,
            _detail_url(
                story_arc_id,
                error=_error_code(exc),
                page=return_page,
                per_page=return_per_page,
            ),
        )
    return _redirect(
        request,
        _detail_url(
            story_arc_id,
            notice="membership-removed",
            page=return_page,
            per_page=return_per_page,
        ),
    )


@router.post("/story-arcs/{story_arc_id}/archive", include_in_schema=False)
async def story_arc_archive(
    story_arc_id: int,
    request: Request,
    _user: AuthenticatedUser,
    session: DbSession,
    expected_revision: Annotated[int, Form(ge=1)],
) -> Response:
    """Soft-archive an arc without deleting canonical issues, files, or memberships."""
    try:
        await _story_arc_service.archive(
            session,
            story_arc_id,
            expected_revision=expected_revision,
        )
        await session.commit()
    except (StoryArcServiceError, IntegrityError) as exc:
        await session.rollback()
        return _redirect(request, _detail_url(story_arc_id, error=_error_code(exc)))
    return _redirect(request, _detail_url(story_arc_id, notice="archived"))


class _DeleteArcConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=1, max_length=512)


class _ArcFileSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    series_file_ids: list[Annotated[int, Field(strict=True, gt=0, le=9223372036854775807)]] = Field(
        default_factory=list, max_length=1000
    )
    series_ids: list[Annotated[int, Field(strict=True, gt=0, le=9223372036854775807)]] = Field(
        default_factory=list, max_length=100
    )
    ids: list[Annotated[int, Field(strict=True, gt=0, le=9223372036854775807)]] = Field(
        max_length=1000
    )
    member_ids: list[Annotated[int, Field(strict=True, gt=0, le=9223372036854775807)]] = Field(
        default_factory=list, max_length=1000
    )


class _ConfirmArcFiles(_ArcFileSelection):
    allow_shared: bool = Field(default=False, strict=True)
    token: str = Field(min_length=1, max_length=512)


@router.post("/story-arcs/{story_arc_id}/delete/cleanup/preview", include_in_schema=False)
async def preview_selected_arc_files(
    story_arc_id: int, body: _ArcFileSelection, user: InteractiveOperatorUser, session: DbSession
) -> Response:
    try:
        plan = await preview_cleanup(
            session,
            story_arc_id,
            user.id,
            body.ids,
            member_ids=body.member_ids,
            series_ids=body.series_ids,
            series_file_ids=body.series_file_ids,
        )
    except StoryArcNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (StoryArcConflictError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from exc
    return JSONResponse(plan, headers={"Cache-Control": "no-store"})


@router.post("/story-arcs/{story_arc_id}/delete/cleanup", include_in_schema=False)
async def confirm_selected_arc_files(
    story_arc_id: int, body: _ConfirmArcFiles, user: InteractiveOperatorUser, session: DbSession
) -> Response:
    from pullbox.utilities.router import _get_manager, _schedule_dispatch

    manager = _get_manager()
    try:
        job = await enqueue_reviewed_cleanup(
            session,
            manager,
            story_arc_id,
            user.id,
            user.username,
            body.ids,
            body.token,
            member_ids=body.member_ids,
            allow_shared=body.allow_shared,
            series_ids=body.series_ids,
            series_file_ids=body.series_file_ids,
        )
        job_id = job.id
        await session.commit()
    except StoryArcNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (StoryArcConflictError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from exc
    _schedule_dispatch(manager)
    return JSONResponse({"job_id": job_id}, status_code=202, headers={"Cache-Control": "no-store"})


@router.post("/story-arcs/{story_arc_id}/delete/recover/{operation}", include_in_schema=False)
async def finish_arc_member_journal(
    story_arc_id: int, operation: UUID, user: InteractiveOperatorUser, session: DbSession
) -> Response:
    from pullbox.utilities.router import _get_manager, _schedule_dispatch

    manager = _get_manager()
    try:
        job = await enqueue_member_recovery(
            session, manager, story_arc_id, operation, user.username
        )
        job_id = job.id
        await session.commit()
    except StoryArcConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    _schedule_dispatch(manager)
    return JSONResponse({"job_id": job_id}, status_code=202, headers={"Cache-Control": "no-store"})


@router.get("/story-arcs/{story_arc_id}/delete/preview", include_in_schema=False)
async def story_arc_delete_preview(
    story_arc_id: int, user: InteractiveOperatorUser, session: DbSession
) -> Response:
    try:
        preview = await preview_arc_deletion(session, story_arc_id, user.id)
    except StoryArcNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    return JSONResponse(preview, headers={"Cache-Control": "no-store"})


@router.get("/story-arcs/{story_arc_id}/delete/placements", include_in_schema=False)
async def story_arc_delete_placements(
    story_arc_id: int,
    _user: InteractiveOperatorUser,
    session: DbSession,
    after: Annotated[int, Query(ge=0, le=9223372036854775807)] = 0,
) -> Response:
    try:
        page = await review_arc_placement_paths(session, story_arc_id, after)
    except StoryArcNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    return JSONResponse(page, headers={"Cache-Control": "no-store"})


@router.get("/story-arcs/{story_arc_id}/delete/member-files", include_in_schema=False)
async def story_arc_member_files(
    story_arc_id: int,
    _user: InteractiveOperatorUser,
    session: DbSession,
    after: Annotated[int, Query(ge=0, le=9223372036854775807)] = 0,
) -> Response:
    try:
        page = await member_files(session, story_arc_id, after)
    except StoryArcNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    return JSONResponse(page, headers={"Cache-Control": "no-store"})


@router.get("/story-arcs/{story_arc_id}/delete/related-series", include_in_schema=False)
async def story_arc_related_series(
    story_arc_id: int,
    _user: InteractiveOperatorUser,
    session: DbSession,
    after: Annotated[int, Query(ge=0, le=9223372036854775807)] = 0,
) -> Response:
    try:
        page = await related_series(session, story_arc_id, after)
    except StoryArcNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    return JSONResponse(page, headers={"Cache-Control": "no-store"})


@router.get(
    "/story-arcs/{story_arc_id}/delete/related-series/{series_id}/{detail}", include_in_schema=False
)
async def story_arc_related_series_detail(
    story_arc_id: int,
    series_id: int,
    detail: Literal["outside-issues", "other-arcs", "files"],
    _user: InteractiveOperatorUser,
    session: DbSession,
    after: Annotated[int, Query(ge=0, le=9223372036854775807)] = 0,
) -> Response:
    read = {"outside-issues": outside_issues, "other-arcs": series_peers, "files": series_files}[
        detail
    ]
    try:
        page = await read(session, story_arc_id, series_id, after)
    except StoryArcNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    return JSONResponse(page, headers={"Cache-Control": "no-store"})


@router.get(
    "/story-arcs/{story_arc_id}/delete/member-files/{file_id}/shared-arcs", include_in_schema=False
)
async def story_arc_member_file_sharing(
    story_arc_id: int,
    file_id: int,
    _user: InteractiveOperatorUser,
    session: DbSession,
    after: Annotated[int, Query(ge=0, le=9223372036854775807)] = 0,
) -> Response:
    try:
        page = await sharing_arcs(session, story_arc_id, file_id, after)
    except StoryArcNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    return JSONResponse(page, headers={"Cache-Control": "no-store"})


@router.post("/story-arcs/{story_arc_id}/delete", include_in_schema=False)
async def story_arc_delete(
    story_arc_id: int,
    confirmation: _DeleteArcConfirmation,
    user: InteractiveOperatorUser,
    session: DbSession,
) -> Response:
    try:
        await delete_reviewed_arc(session, story_arc_id, user.id, confirmation.token)
        await session.commit()
    except StoryArcNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except StoryArcConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    return JSONResponse({"deleted": True})
