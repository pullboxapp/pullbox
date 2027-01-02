"""Series and issue detail UI routes."""

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import suppress
from dataclasses import asdict
from typing import Annotated, cast
from urllib.parse import unquote, urlencode, urlsplit

import structlog
from fastapi import APIRouter, Form, HTTPException, Path, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError as SchemaValidationError
from sqlalchemy import ColumnElement, and_, false, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, load_only
from starlette.responses import Response

from pullbox.api.deps import AuthenticatedUser, DbSession, DeletionToken, InteractiveOperatorUser
from pullbox.composition.airdcpp import (
    get_airdcpp_search_coordinator,
    get_airdcpp_supervisor_registry,
    load_airdcpp_search_clients,
)
from pullbox.config import get_settings
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile
from pullbox.models.metadata_baseline import IssueMetadataBaseline
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.models.series import Series
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcPlacement,
    StoryArcPlacementMode,
    StoryArcPlacementState,
)
from pullbox.schemas.whats_new import WhatsNewIssueSelection
from pullbox.services import (
    character_issues,
    character_presentation,
    creator_artwork,
    creator_issues,
    creator_presentation,
    creator_profiles,
    digital_copies,
    file_variants,
    issue_character_editor,
    issue_creator_links,
    subject_relationships,
)
from pullbox.services.airdcpp_route_tokens import (
    can_override_dc_rejection,
    get_airdcpp_route_token_store,
)
from pullbox.services.airdcpp_search_types import AirDcppSearchProgress
from pullbox.services.deletion_preview import DeleteScope
from pullbox.services.detail_acquisition import (
    DetailState,
    detail_facts,
    detail_state,
    pending_lane,
    set_monitoring,
)
from pullbox.services.issue_file_service import resolve_configured_utility_trash_dir
from pullbox.services.issue_search_sources import (
    SourceRetryUnavailableError,
    dc_failures,
    record_dc_retry,
    retry_dc_clients,
    source_failures,
)
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.metadata_sync import sync_settings
from pullbox.services.reader_arc_order import reader_arc_exists
from pullbox.services.reader_eligibility import readable_issue
from pullbox.services.reading_query_service import (
    load_reader_issue_access,
    load_series_read_action,
    load_series_reading_aggregates,
    load_visible_issue_states,
)
from pullbox.services.search_service import load_issue_search_target
from pullbox.services.series_completion import seed_source
from pullbox.services.series_service import SeriesService
from pullbox.services.whats_new_actions import WhatsNewSelectionError
from pullbox.services.whats_new_grab import validate_issue_selection
from pullbox.ui import issue_search as search_view
from pullbox.ui.comicvine_series_search import wrap_comicvine_provider_for_ui_cache
from pullbox.ui.detail_metadata import load_detail_metadata
from pullbox.ui.reading_presenters import IssueReadingView, present_issue_reading

logger = structlog.get_logger(__name__)

router = APIRouter()
issue_router = APIRouter()

_GetTemplates = Callable[[], Jinja2Templates]
_BuildContext = Callable[..., dict[str, object]]

_get_templates: _GetTemplates | None = None
_build_context: _BuildContext | None = None


def configure_series_detail_routes(
    *,
    get_templates: _GetTemplates,
    build_context: _BuildContext,
) -> None:
    """Provide shared UI runtime dependencies from the facade module."""
    global _get_templates, _build_context
    _get_templates = get_templates
    _build_context = build_context


def _templates() -> Jinja2Templates:
    if _get_templates is None:
        msg = "series detail routes have not been configured with templates"
        raise RuntimeError(msg)
    return _get_templates()


def _ctx(request: Request, user: object | None = None, **kwargs: object) -> dict[str, object]:
    if _build_context is None:
        msg = "series detail routes have not been configured with a context builder"
        raise RuntimeError(msg)
    context: Mapping[str, object] = _build_context(request, user, **kwargs)
    return dict(context)


async def _release_issue_context(
    session: DbSession, issue_id: int, value: str | None
) -> dict[str, object] | None:
    if value is None:
        return None
    try:
        selected = WhatsNewIssueSelection.model_validate_json(value)
        if selected.issue_id != issue_id:
            raise WhatsNewSelectionError("This release does not authorize that issue.")
        await validate_issue_selection(session, selected)
    except (SchemaValidationError, WhatsNewSelectionError) as exc:
        detail = (
            str(exc)
            if isinstance(exc, WhatsNewSelectionError)
            else "Invalid release selection. Reload What's New."
        )
        raise HTTPException(409, detail) from exc
    return selected.model_dump()


def _pull_list_return_url(return_to: str | None) -> str:
    """Accept only an application-local Pull List URL for detail navigation."""
    if not return_to:
        return "/pull-list"
    parsed = urlsplit(return_to)
    if parsed.scheme or parsed.netloc or parsed.path != "/pull-list":
        return "/pull-list"
    return parsed.path + (f"?{parsed.query}" if parsed.query else "")


async def load_series_issues_context(
    session: DbSession,
    series_id: int,
    issue_status: str | None,
    page: int,
    *,
    user_id: int,
    sort: str = "-issue_number",
) -> dict[str, object]:
    """Load issue stats and paginated issues for a series."""
    facts = detail_facts(Issue.series_id == series_id)
    f = facts.c
    counts = await session.execute(
        select(
            f.status, func.count(), func.count().filter(f.review), func.count().filter(f.searchable)
        ).group_by(f.status)
    )
    status_counts = {}
    review_count = searchable_count = 0
    for status, count, review, searchable in counts:
        status_counts[status] = count
        review_count += review
        searchable_count += searchable
    owned_count = status_counts.get("owned", 0)
    wanted_count = status_counts.get("wanted", 0)
    downloading_count = status_counts.get("downloading", 0)
    total_issue_count = sum(status_counts.values())
    per_page = 50
    issue_filters: list[ColumnElement[bool]] = []
    filtered_total = total_issue_count
    if issue_status == "review":
        issue_filters.append(f.review)
        filtered_total = review_count
    elif issue_status:
        issue_filters.append(f.status == issue_status)
        filtered_total = status_counts.get(issue_status, 0)
    total_pages = max(1, (filtered_total + per_page - 1) // per_page)
    page = min(page, total_pages)
    offset = (page - 1) * per_page

    if sort.startswith("-"):
        sort_field = sort[1:]
        sort_desc = True
    else:
        sort_field = sort
        sort_desc = False

    sort_column = {
        "issue_number": Issue.issue_number,
        "title": Issue.title,
        "release_date": func.coalesce(Issue.store_date, Issue.release_date),
        "status": f.status,
    }.get(sort_field, Issue.issue_number)

    order_clause = sort_column.desc().nullslast() if sort_desc else sort_column.asc().nullslast()

    issues_result = await session.execute(
        select(
            Issue,
            readable_issue(),
            f.status,
            f.active,
            f.pending,
            f.stale,
            pending_lane("queue"),
            pending_lane("recovery"),
        )
        .join_from(Issue, facts, Issue.id == f.id)
        .options(
            load_only(
                Issue.id,
                Issue.issue_number,
                Issue.issue_number_text,
                Issue.title,
                Issue.release_date,
                Issue.store_date,
                Issue.status,
            ),
        )
        .where(*issue_filters)
        .order_by(order_clause, Issue.id)
        .limit(per_page)
        .offset(offset)
    )
    rows = issues_result.all()
    issues = [row[0] for row in rows]
    issue_actions = {row[0].id: DetailState(*row[2:]) for row in rows}
    issue_ids = tuple(issue.id for issue in issues)
    reading_states = await load_visible_issue_states(
        session,
        user_id=user_id,
        issue_ids=issue_ids,
    )
    reader_enabled = get_settings().reader_enabled
    issue_reading_views = {
        issue.id: present_issue_reading(
            reading_states.get(issue.id),
            readable=reader_enabled and readable,
        )
        for issue, readable, *_ in rows
    }
    reading_aggregates = await load_series_reading_aggregates(
        session,
        user_id=user_id,
        series_ids=(series_id,),
    )

    return {
        "issues": issues,
        "issue_actions": issue_actions,
        "review_count": review_count,
        "searchable_count": searchable_count,
        "owned_count": owned_count,
        "wanted_count": wanted_count,
        "downloading_count": downloading_count,
        "total_issue_count": total_issue_count,
        "filtered_total": filtered_total,
        "page": page,
        "total_pages": total_pages,
        "issue_status": issue_status or "",
        "issue_sort": sort,
        "issue_reading_views": issue_reading_views,
        "series_reading_aggregate": reading_aggregates.get(series_id),
    }


def _issues_version(
    series: Series, user_id: int, context: Mapping[str, object], request: Request
) -> str:
    """Fingerprint the panel and its out-of-band footer before rendering either one."""
    rows = [
        (i.id, i.issue_number, i.issue_number_text, i.title, i.store_date, i.release_date, i.status)
        for i in cast("list[Issue]", context["issues"])
    ]
    # The rest of the context includes per-user reading views, totals, sort and page.
    inputs = (
        user_id,
        get_settings().reader_enabled,
        request.query_params.get("import_source") == "copy",
        series.id,
        series.title,
        series.year_start,
        series.monitored,
        series.comicvine_id,
        rows,
        {k: v for k, v in context.items() if k != "issues"},
    )
    return hashlib.sha256(repr(inputs).encode()).hexdigest()


async def _load_issue_detail_record(session: DbSession, issue_id: int) -> Issue | None:
    result = await session.execute(
        select(Issue)
        .options(
            joinedload(Issue.series).joinedload(Series.publisher),
            joinedload(Issue.library_file),
            joinedload(Issue.creators),
        )
        .where(Issue.id == issue_id)
    )
    return result.unique().scalar_one_or_none()


async def _issue_cover_fallback(session: DbSession, issue: Issue) -> bool:
    """A verified link can supply an issue image even without a stored CDN URL."""
    if issue.cover_path or issue.cover_url or not issue.series or not issue.series.cover_path:
        return False
    return bool(
        await session.scalar(
            select(IssueExternalIdentity.id)
            .where(
                IssueExternalIdentity.issue_id == issue.id,
                IssueExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
            )
            .limit(1)
        )
    )


async def _issue_reading_view(
    session: DbSession,
    *,
    user_id: int,
    issue: Issue,
    reader_enabled: bool,
) -> IssueReadingView:
    states = await load_visible_issue_states(session, user_id=user_id, issue_ids=(issue.id,))
    access = await load_reader_issue_access(session, issue_id=issue.id) if reader_enabled else None
    return present_issue_reading(states.get(issue.id), readable=bool(access and access.readable))


@router.get("/series/{series_id}", response_class=HTMLResponse, include_in_schema=False)
async def series_detail(
    request: Request,
    series_id: int,
    user: AuthenticatedUser,
    session: DbSession,
    issue_status: str | None = Query(None),
    page: int = Query(1, ge=1),
    issue_sort: str = Query("-issue_number"),
    source: Annotated[str | None, Query(alias="from")] = None,
    return_to: str | None = Query(None),
) -> Response:
    """Render the series detail page with issues."""
    query_started = time.monotonic()
    result = await session.execute(
        select(Series)
        .options(
            joinedload(Series.publisher),
            joinedload(Series.parent_series),
            joinedload(Series.child_series),
        )
        .where(Series.id == series_id)
    )
    series = result.unique().scalar_one_or_none()
    if series is None:
        request.state.series_detail_query_ms = round(
            (time.monotonic() - query_started) * 1000,
            2,
        )
        return RedirectResponse(url="/series", status_code=302)

    issues_ctx = await load_series_issues_context(
        session,
        series_id,
        issue_status,
        page,
        user_id=user.id,
        sort=issue_sort,
    )

    file_count: int = (
        await session.execute(
            select(func.count(LibraryFile.id)).where(
                LibraryFile.issue_id.in_(select(Issue.id).where(Issue.series_id == series_id))
            )
        )
    ).scalar_one()
    series_read_action = (
        await load_series_read_action(session, user_id=user.id, series_id=series_id)
        if get_settings().reader_enabled
        else None
    )
    request.state.series_detail_query_ms = round(
        (time.monotonic() - query_started) * 1000,
        2,
    )

    render_started = time.monotonic()
    response = _templates().TemplateResponse(
        request,
        "pages/series_detail.html",
        _ctx(
            request,
            user,
            series=series,
            detail=await load_detail_metadata(session, series),
            can_complete_series=bool(
                seed_source(series.issue_catalog_state, series.metadata_source)
            ),
            issues_version=_issues_version(series, user.id, issues_ctx, request),
            metadata_sync=await sync_settings(session, series_id),
            file_count=file_count,
            series_read_action=series_read_action,
            detail_origin=source if source == "pull-list" else None,
            detail_back_url=(
                _pull_list_return_url(return_to) if source == "pull-list" else "/series"
            ),
            **issues_ctx,
        ),
    )
    request.state.series_detail_render_ms = round(
        (time.monotonic() - render_started) * 1000,
        2,
    )
    return response


@issue_router.get("/issues/{issue_id}", response_class=HTMLResponse, include_in_schema=False)
async def issue_detail(
    request: Request,
    issue_id: int,
    user: AuthenticatedUser,
    session: DbSession,
    read: str | None = Query(None),
    source: str | None = Query(None, max_length=50),
    story_arc_id: Annotated[int | None, Query(ge=1)] = None,
    story_arc_page: Annotated[int, Query(ge=1)] = 1,
    story_arc_per_page: Annotated[int, Query(ge=1, le=100)] = 25,
    entry_id: Annotated[int | None, Query(ge=1)] = None,
    reading_series_id: Annotated[int | None, Query(ge=1)] = None,
) -> Response:
    """Render the issue detail page, fetching metadata on-demand if missing."""
    if request.query_params.get("replacement") == "search":
        return RedirectResponse(f"/issues/{issue_id}/search", status_code=303)
    issue = await _load_issue_detail_record(session, issue_id)
    if reading_series_id is not None and (issue is None or issue.series_id != reading_series_id):
        return RedirectResponse(url=f"/series/{reading_series_id}", status_code=303)
    if issue is None:
        if source == "story-arc" and story_arc_id is not None:
            if not await reader_arc_exists(session, story_arc_id):
                return RedirectResponse("/story-arcs?error=reader-arc-gone", status_code=303)
            query = urlencode(
                {
                    "page": story_arc_page,
                    "per_page": story_arc_per_page,
                    "error": "reader-issue-gone",
                }
            )
            return RedirectResponse(f"/story-arcs/{story_arc_id}?{query}", status_code=303)
        return RedirectResponse(url="/series", status_code=302)

    story_arc_origin = None
    arc_chapter = None
    arc_copy_paths: list[str] = []
    reader_manifest_url = f"/api/v1/reader/issues/{issue_id}/manifest"
    if source == "story-arc" and story_arc_id is not None:
        reader_manifest_url += f"?story_arc_id={story_arc_id}"
        if entry_id is not None:
            reader_manifest_url += f"&entry_id={entry_id}"
        arc_context = (
            select(StoryArc, IssueStoryArc.sequence_number, StoryArcPlacement.placement_path)
            .select_from(StoryArc)
            .join(IssueStoryArc, IssueStoryArc.story_arc_id == StoryArc.id)
            .outerjoin(
                StoryArcPlacement,
                and_(
                    StoryArcPlacement.issue_story_arc_id == IssueStoryArc.id,
                    StoryArcPlacement.library_file_id == issue.library_file.id
                    if issue.library_file is not None
                    else false(),
                    StoryArcPlacement.mode == StoryArcPlacementMode.COPY,
                    StoryArcPlacement.state == StoryArcPlacementState.CURRENT,
                    StoryArcPlacement.operation_token.is_(None),
                ),
            )
            .where(
                StoryArc.id == story_arc_id,
                IssueStoryArc.issue_id == issue.id,
            )
            .order_by(StoryArcPlacement.placement_path)
        )
        if entry_id is not None:
            arc_context = arc_context.where(IssueStoryArc.id == entry_id)
        arc_rows = (await session.execute(arc_context)).all()
        if arc_rows:
            story_arc_origin, arc_chapter, _ = arc_rows[0]
            arc_copy_paths = [path for _, _, path in arc_rows if path is not None]
    elif reading_series_id is not None:
        reader_manifest_url += f"?reading_series_id={reading_series_id}"
    issue_detail_back_url = (
        f"/story-arcs/{story_arc_origin.id}?"
        f"{urlencode({'page': story_arc_page, 'per_page': story_arc_per_page})}"
        if story_arc_origin is not None
        else f"/series/{issue.series_id}"
    )

    # Legacy enrichment cannot distinguish a missing value from a protected blank.
    # Once an issue has a baseline, only explicit, provenance-aware refresh may fill it.
    if (
        issue.comicvine_id
        and not issue.description
        and not await session.scalar(
            select(IssueMetadataBaseline.issue_id).where(IssueMetadataBaseline.issue_id == issue.id)
        )
        and not await session.scalar(
            select(
                select(IssueExternalIdentity.id)
                .where(
                    IssueExternalIdentity.issue_id == issue.id,
                    IssueExternalIdentity.identity_namespace != IdentityNamespace.COMICVINE,
                    IssueExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
                )
                .exists()
            )
        )
    ):
        try:
            from pullbox.core.comicvine_key import get_comicvine_api_key
            from pullbox.providers.metadata.comicvine import ComicVineError, ComicVineProvider

            api_key = await get_comicvine_api_key(session)
            provider = ComicVineProvider(api_key=api_key)
            provider = wrap_comicvine_provider_for_ui_cache(provider, request)
            meta = await provider.get_issue(str(issue.comicvine_id))

            if meta.description and not issue.description:
                issue.description = meta.description
            if meta.comicvine_url and not issue.comicvine_url:
                issue.comicvine_url = meta.comicvine_url
            if meta.store_date:
                from pullbox.services.metadata_service import _parse_date

                parsed = _parse_date(meta.store_date)
                if parsed and not issue.store_date:
                    issue.store_date = parsed
            if meta.cover_url and not issue.cover_url:
                issue.cover_url = meta.cover_url

            issue.metadata_source = "comicvine"
            await session.flush()
            logger.info(
                "issue_metadata_enriched",
                issue_id=issue.id,
                comicvine_id=issue.comicvine_id,
            )
        except (ComicVineError, Exception):
            logger.exception("issue_metadata_enrich_failed", issue_id=issue.id)

    reader_enabled = get_settings().reader_enabled
    issue_reading = await _issue_reading_view(
        session,
        user_id=user.id,
        issue=issue,
        reader_enabled=reader_enabled,
    )
    deep_open_requested = read == "1"
    open_reader_on_load = deep_open_requested and issue_reading.primary_label is not None

    paired_import_metadata_enabled = False
    if getattr(get_settings(), "metadata_paired_import_writer_enabled", False):
        from pullbox.core.library_policy import (
            load_effective_library_ingest_policy,
            load_library_ingest_policy,
        )

        policy = (
            await load_effective_library_ingest_policy(session, issue.series.library_root_id)
            if issue.series.library_root_id is not None
            else await load_library_ingest_policy(session)
        )
        paired_import_metadata_enabled = policy.update_embedded_comicinfo_from_match

    cover_review = None
    copy_roots: list[str] = []
    extra_copies = []
    if issue.library_file and issue.status == IssueStatus.OWNED:
        cover_reviews = await file_variants.reviews(session, issue_id)
        cover_review = cover_reviews.get(issue.library_file.id)
        copy_roots = await digital_copies.registration_roots(session)
        for copy in await session.scalars(
            select(LibraryFile)
            .where(LibraryFile.copy_issue_id == issue_id)
            .order_by(LibraryFile.id)
        ):
            view = cover_reviews.get(copy.id)
            extra_copies.append(
                {
                    "id": copy.id,
                    "path": copy.file_path,
                    "size": copy.file_size,
                    "format": copy.file_format.value,
                    "revision": file_variants.placement(copy),
                    "cover": asdict(view) if view else None,
                }
            )
    return _templates().TemplateResponse(
        request,
        "pages/issue_detail.html",
        _ctx(
            request,
            user,
            issue=issue,
            action=await detail_state(session, issue.id),
            detail=await load_detail_metadata(session, issue.series, issue),
            file_cover=asdict(cover_review) if cover_review else None,
            copy_roots=copy_roots,
            digital_copies=extra_copies,
            issue_cover_fallback=await _issue_cover_fallback(session, issue),
            metadata_sync=await sync_settings(session),
            paired_import_metadata_enabled=paired_import_metadata_enabled,
            creator_cards=await creator_presentation.issue_cards(session, issue.id),
            issue_cast=await character_presentation.library_cast(session, issue.id),
            issue_subjects=(await subject_relationships.read(session, [issue.id]))[issue.id],
            issue_story_arc_origin=story_arc_origin,
            issue_arc_chapter=arc_chapter,
            issue_arc_copy_paths=arc_copy_paths,
            reader_manifest_url=reader_manifest_url,
            issue_detail_back_url=issue_detail_back_url,
            reader_enabled=reader_enabled,
            issue_reading=issue_reading,
            open_reader_on_load=open_reader_on_load,
            reader_deep_open_unavailable=deep_open_requested and not open_reader_on_load,
        ),
    )


@issue_router.get("/issues/{issue_id}/search", response_class=HTMLResponse, include_in_schema=False)
async def issue_search(
    request: Request,
    issue_id: int,
    user: AuthenticatedUser,
    session: DbSession,
    origin: Annotated[str, Query(max_length=80)] = "issue",
    return_query: Annotated[str, Query(max_length=4096)] = "",
    release_selection: Annotated[str | None, Query(max_length=512)] = None,
) -> Response:
    """Load the workspace without running or recording an acquisition search."""
    selection = await _release_issue_context(session, issue_id, release_selection)
    target = await load_issue_search_target(session, issue_id)
    if target is None:
        raise HTTPException(404, "Issue not found")
    back_url, back_label = search_view.return_link(target, origin, return_query)
    return _templates().TemplateResponse(
        request,
        "pages/issue_search.html",
        _ctx(
            request,
            user,
            target=target,
            columns=search_view.COLUMNS,
            back_url=back_url,
            back_label=back_label,
            release_selection=selection,
        ),
        headers={"Cache-Control": "no-store"},
    )


@issue_router.get(
    "/htmx/issues/{issue_id}/metadata",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def htmx_issue_metadata(
    request: Request,
    issue_id: int,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Render committed metadata only; no provider calls or full-page replacement."""
    issue = await _load_issue_detail_record(session, issue_id)
    if issue is None:
        return Response(status_code=404)
    reader_enabled = get_settings().reader_enabled
    reading = await _issue_reading_view(
        session, user_id=user.id, issue=issue, reader_enabled=reader_enabled
    )
    return _templates().TemplateResponse(
        request,
        "partials/issue_metadata_content.html",
        _ctx(
            request,
            user,
            issue=issue,
            action=await detail_state(session, issue.id),
            detail=await load_detail_metadata(session, issue.series, issue),
            creator_cards=await creator_presentation.issue_cards(session, issue.id),
            issue_cast=await character_presentation.library_cast(session, issue.id),
            issue_subjects=(await subject_relationships.read(session, [issue.id]))[issue.id],
            reader_enabled=reader_enabled,
            issue_reading=reading,
        ),
    )


_CHARACTER_PATH = "/htmx/issues/{issue_id}/character-memberships/{appearance_id}"


@issue_router.get(_CHARACTER_PATH, response_class=HTMLResponse, include_in_schema=False)
async def review_issue_character(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    issue_id: int,
    appearance_id: int,
) -> Response:
    try:
        review = await issue_character_editor.preview(session, user.id, issue_id, appearance_id)
    except ValueError as exc:
        raise HTTPException(404, "This character is no longer available for review.") from exc
    return _templates().TemplateResponse(
        request,
        "partials/issue_character_review.html",
        _ctx(request, user, review=review, issue_id=issue_id),
        headers={"Cache-Control": "no-store"},
    )


@issue_router.post(_CHARACTER_PATH, response_class=HTMLResponse, include_in_schema=False)
async def decide_issue_character(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    issue_id: int,
    appearance_id: int,
    review_token: Annotated[str, Form(max_length=512)],
    choice: Annotated[str, Form(pattern=r"^(local|undo|[1-9][0-9]{0,18})$")],
) -> Response:
    if request.query_params or len((await request.form()).multi_items()) != 2:
        raise HTTPException(422, "Submit only the reviewed character and decision.")
    try:
        await issue_character_editor.decide(
            session, user.id, issue_id, appearance_id, review_token, choice
        )
        cast = await character_presentation.library_cast(session, issue_id)
        await session.commit()
    except (ValueError, IntegrityError) as exc:
        await session.rollback()
        raise HTTPException(409, "Character or evidence changed. Reopen the review.") from exc
    logger.info(
        "issue_character_decision",
        issue_id=issue_id,
        appearance_id=appearance_id,
        decision="confirmed" if choice.isdigit() else choice,
        user_id=user.id,
    )
    return _templates().TemplateResponse(
        request,
        "partials/issue_detail_characters.html",
        _ctx(request, user, issue={"id": issue_id}, issue_cast=cast),
        headers={"Cache-Control": "no-store"},
    )


_CREDIT_PATH = "/htmx/issues/{issue_id}/creator-credits/{creator_id}"


@issue_router.get(_CREDIT_PATH, response_class=HTMLResponse, include_in_schema=False)
async def review_issue_creator(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    issue_id: int,
    creator_id: int,
) -> Response:
    try:
        review, token = await issue_creator_links.preview(session, user.id, issue_id, creator_id)
    except ValueError as exc:
        raise HTTPException(404, "This credit is no longer available for review.") from exc
    return _templates().TemplateResponse(
        request,
        "partials/issue_creator_review.html",
        _ctx(request, user, review=review, review_token=token, issue_id=issue_id),
        headers={"Cache-Control": "no-store"},
    )


@issue_router.post(_CREDIT_PATH, response_class=HTMLResponse, include_in_schema=False)
async def decide_issue_creator(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    issue_id: int,
    creator_id: int,
    review_token: Annotated[str, Form(max_length=512)],
    choice: Annotated[str, Form(pattern=r"^(local|undo|[1-9][0-9]{0,18})$")],
) -> Response:
    if request.query_params or len((await request.form()).multi_items()) != 2:
        raise HTTPException(422, "Submit only the reviewed credit and decision.")
    try:
        await issue_creator_links.decide(
            session, user.id, issue_id, creator_id, review_token, choice
        )
        cards = await creator_presentation.issue_cards(session, issue_id)
        series_id = await session.scalar(select(Issue.series_id).where(Issue.id == issue_id))
        await session.commit()
    except (ValueError, IntegrityError) as exc:
        await session.rollback()
        raise HTTPException(409, "Credit or evidence changed. Reopen the review.") from exc
    logger.info(
        "issue_creator_decision",
        issue_id=issue_id,
        creator_id=creator_id,
        decision="confirmed" if choice.isdigit() else choice,
        user_id=user.id,
    )
    return _templates().TemplateResponse(
        request,
        "partials/issue_detail_creators.html",
        _ctx(request, user, issue={"id": issue_id, "series_id": series_id}, creator_cards=cards),
        headers={"Cache-Control": "no-store"},
    )


@issue_router.get(
    "/htmx/subjects/{subject_id}/issues", response_class=HTMLResponse, include_in_schema=False
)
async def htmx_subject_issues(
    request: Request,
    subject_id: Annotated[int, Path(gt=0, le=2**63 - 1)],
    issue_id: Annotated[int, Query(gt=0, le=2**63 - 1)],
    user: AuthenticatedUser,
    session: DbSession,
    page: Annotated[int, Query(ge=1, le=2**31 - 1)] = 1,
) -> Response:
    limit = 50
    result = await subject_relationships.list_issues(
        session, subject_id, limit=limit, offset=(page - 1) * limit, issue_id=issue_id
    )
    if not result:
        return Response(status_code=404)
    return _templates().TemplateResponse(
        request,
        "partials/subject_issues.html",
        _ctx(request, user, subject_id=subject_id, issue_id=issue_id, result=result, page=page),
        headers={"Cache-Control": "private, no-store"},
    )


@issue_router.get(
    "/htmx/characters/{character_id}/issues", response_class=HTMLResponse, include_in_schema=False
)
async def htmx_character_issues(
    request: Request,
    character_id: Annotated[int, Path(gt=0, le=2**31 - 1)],
    user: AuthenticatedUser,
    session: DbSession,
    page: Annotated[int, Query(ge=1, le=2**31 - 1)] = 1,
    library: bool = False,
) -> Response:
    """Character navigation always uses confirmed links and saved main-story credits."""
    limit = 50
    group, result = await character_issues.linked_issues(
        session, character_id, limit=limit, offset=(page - 1) * limit, library=library
    )
    if result is None:
        return Response(status_code=404)
    prefs = character_presentation.Preferences(await read_source_policies(session))
    return _templates().TemplateResponse(
        request,
        "partials/character_issues.html",
        _ctx(
            request,
            user,
            character=await prefs.modal_profile(session, group),
            character_id=character_id,
            library=library,
            result=result,
            page=page,
        ),
        headers={"Cache-Control": "private, no-store"},
    )


@issue_router.get(
    "/htmx/creators/{profile_id}/issues", response_class=HTMLResponse, include_in_schema=False
)
async def htmx_creator_issues(
    request: Request,
    profile_id: Annotated[int, Path(gt=0, le=2**63 - 1)],
    user: AuthenticatedUser,
    session: DbSession,
    page: Annotated[int, Query(ge=1, le=2**31 - 1)] = 1,
    role: Annotated[str, Query(max_length=107)] = "",
    library: bool = False,
) -> Response:
    """Render saved creator details; a missing portrait never delays navigation."""
    people = await creator_profiles.group(session, profile_id)
    if not people:
        return Response(status_code=404)
    limit = 50
    result, roles = await creator_issues.profile_page(
        session, people, limit=limit, offset=(page - 1) * limit, role=role, library=library
    )
    profile = creator_profiles.presentation(people, await read_source_policies(session))
    cached = await creator_artwork.cached_ids(session, people)
    portrait = next((p.id for p in people if p.id in cached), None)
    portrait_url = None
    if portrait:
        portrait_url = f"/api/v1/creators/{portrait}/portrait?cached_only=true"
    elif creator_artwork.source(people):
        portrait_url = f"/api/v1/creators/{people[0].id}/portrait"
    return _templates().TemplateResponse(
        request,
        "partials/creator_issues.html",
        _ctx(
            request,
            user,
            creator=profile,
            library=library,
            profile_id=profile_id,
            initials=creator_presentation.initials(str(profile["name"])),
            portrait_url=portrait_url,
            providers=[creator_presentation.provider_link(p) for p in people],
            roles=roles,
            role=role,
            result=result,
            page=page,
        ),
        headers={"Cache-Control": "private, no-store"},
    )


@issue_router.get(
    "/htmx/issues/{issue_id}/reading",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def htmx_issue_reading_hero(
    request: Request,
    issue_id: int,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Refresh only the issue hero after a private reading-state command."""
    issue = await _load_issue_detail_record(session, issue_id)
    if issue is None:
        return Response(status_code=404)
    reader_enabled = get_settings().reader_enabled
    issue_reading = await _issue_reading_view(
        session,
        user_id=user.id,
        issue=issue,
        reader_enabled=reader_enabled,
    )
    return _templates().TemplateResponse(
        request,
        "partials/issue_detail_hero.html",
        _ctx(
            request,
            user,
            issue=issue,
            action=await detail_state(session, issue.id),
            detail=await load_detail_metadata(session, issue.series, issue),
            issue_cover_fallback=await _issue_cover_fallback(session, issue),
            reader_enabled=reader_enabled,
            issue_reading=issue_reading,
        ),
    )


@issue_router.get(
    "/htmx/issues/{issue_id}/reading-row",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def htmx_issue_reading_row(
    request: Request,
    issue_id: int,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Refresh one series issue row and its reading aggregate after mutation."""
    result = await session.execute(
        select(Issue).options(joinedload(Issue.series)).where(Issue.id == issue_id)
    )
    issue = result.unique().scalar_one_or_none()
    if issue is None:
        return Response(status_code=404)
    aggregates = await load_series_reading_aggregates(
        session,
        user_id=user.id,
        series_ids=(issue.series_id,),
    )
    issue_reading_views = {
        issue.id: await _issue_reading_view(
            session, user_id=user.id, issue=issue, reader_enabled=get_settings().reader_enabled
        )
    }
    return _templates().TemplateResponse(
        request,
        "partials/series_issue_reading_row_bundle.html",
        _ctx(
            request,
            user,
            issue=issue,
            series=issue.series,
            issue_actions={issue.id: await detail_state(session, issue.id)},
            issue_reading_views=issue_reading_views,
            series_reading_aggregate=aggregates.get(issue.series_id),
        ),
    )


@issue_router.get(
    "/htmx/issues/{issue_id}/dc-search-status",
    response_class=JSONResponse,
    include_in_schema=False,
)
async def htmx_issue_dc_search_status(
    issue_id: int,
    user: AuthenticatedUser,
    session: DbSession,
    release_selection: Annotated[str | None, Query(max_length=512)] = None,
) -> JSONResponse:
    """Return a secret-free cooldown projection without reserving a search."""
    del user
    await _release_issue_context(session, issue_id, release_selection)
    if not get_settings().airdcpp_enabled or await session.get(Issue, issue_id) is None:
        return JSONResponse({"available": False, "client_count": 0, "remaining_seconds": 0})
    registry = get_airdcpp_supervisor_registry()
    coordinator = get_airdcpp_search_coordinator()
    if registry is None or coordinator is None:
        return JSONResponse({"available": False, "client_count": 0, "remaining_seconds": 0})
    clients = await load_airdcpp_search_clients(session, registry)
    await session.commit()
    waits = await coordinator.cooldown_status(tuple(client.config_id for client in clients))
    return JSONResponse(
        {
            "available": bool(clients),
            "client_count": len(clients),
            "remaining_seconds": max(waits.values(), default=0),
        }
    )


@issue_router.get(
    "/htmx/issues/{issue_id}/dc-search-results",
    response_class=StreamingResponse,
    include_in_schema=False,
)
async def htmx_issue_dc_search_results(
    request: Request,
    issue_id: int,
    user: AuthenticatedUser,
    session: DbSession,
    release_selection: Annotated[str | None, Query(max_length=512)] = None,
    retry_source: Annotated[str | None, Query(max_length=64)] = None,
    search_log_id: Annotated[int | None, Query(gt=0)] = None,
) -> Response:
    """Stream DC-only progress after existing source results have rendered."""
    discovery = await _release_issue_context(session, issue_id, release_selection)
    if not get_settings().airdcpp_enabled:
        return Response(status_code=409 if retry_source is not None else 404)
    target = await load_issue_search_target(session, issue_id)
    if target is None:
        return Response(status_code=409 if retry_source is not None else 404)
    registry = get_airdcpp_supervisor_registry()
    coordinator = get_airdcpp_search_coordinator()
    if registry is None or coordinator is None:
        return Response(status_code=409 if retry_source is not None else 404)
    clients = await load_airdcpp_search_clients(session, registry)
    if retry_source is not None:
        try:
            clients = await retry_dc_clients(
                session, issue_id, search_log_id, retry_source, clients
            )
        except SourceRetryUnavailableError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
    await session.commit()
    if not clients:
        return Response(status_code=404)

    template = _templates().get_template("partials/issue_search_results.html")

    async def stream() -> AsyncIterator[str]:
        progress_queue: asyncio.Queue[AirDcppSearchProgress] = asyncio.Queue(maxsize=64)

        async def on_progress(progress: AirDcppSearchProgress) -> None:
            await progress_queue.put(progress)

        search_task = asyncio.create_task(
            coordinator.search(
                clients,
                target,
                manual=True,
                on_progress=on_progress,
            )
        )
        try:
            while not search_task.done() or not progress_queue.empty():
                progress_task = asyncio.create_task(progress_queue.get())
                done, _pending = await asyncio.wait(
                    {progress_task, search_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if progress_task in done:
                    progress = progress_task.result()
                    yield _sse_frame(
                        {
                            "kind": "progress",
                            "progress": {
                                "config_id": progress.config_id,
                                "state": progress.state.value,
                                "remaining_seconds": progress.remaining_seconds,
                            },
                        }
                    )
                else:
                    progress_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await progress_task

            from pullbox.services.airdcpp_automatic_search import filter_dc_results
            from pullbox.services.search_history import record_dc_stream

            outcome = await filter_dc_results(session, issue_id, await search_task)
            await _release_issue_context(session, issue_id, release_selection)
            issue_ctx = await search_view.action_context(session, target)
            if retry_source is None:
                recorded = await record_dc_stream(session, issue_id, search_log_id, outcome)
            else:
                recorded = await record_dc_retry(session, target, outcome)
            await session.commit()
            route_store = get_airdcpp_route_token_store()
            rows = []
            for rejected, candidates in ((False, outcome.matched), (True, outcome.rejected)):
                for candidate in candidates:
                    token = None
                    if not rejected or can_override_dc_rejection(candidate):
                        token = route_store.issue(
                            candidate,
                            issue_id=target.issue_id,
                            user_id=user.id,
                            search_log_id=recorded,
                        )
                    rows.append(
                        search_view.dc_release(
                            candidate,
                            issue=issue_ctx,
                            token=token,
                            rejected=rejected,
                            release_selection=discovery,
                            search_log_id=recorded,
                        )
                    )
            html = template.render(
                _ctx(
                    request,
                    user,
                    rows=rows,
                    search_log_id=recorded,
                    partial=outcome.partial,
                    failures=dc_failures(outcome),
                    dc=True,
                    search_time_ms=outcome.elapsed_ms,
                )
            )
            result_count = len(outcome.matched) + len(outcome.rejected)
            qualifier = " partial" if outcome.partial else ""
            yield _sse_frame(
                {
                    "kind": "results",
                    "html": html,
                    "summary": f"{result_count} Direct Connect results{qualifier}.",
                }
            )
        finally:
            if not search_task.done():
                search_task.cancel()
                with suppress(asyncio.CancelledError):
                    await search_task

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )


def _sse_frame(payload: dict[str, object]) -> str:
    return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n"


@issue_router.post(
    "/htmx/issues/{issue_id}/toggle",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def htmx_toggle_issue_status(
    request: Request,
    issue_id: int,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Toggle issue status between wanted and skipped (HTMX partial)."""
    result = await session.execute(
        select(Issue).options(joinedload(Issue.series)).where(Issue.id == issue_id)
    )
    issue = result.scalar_one_or_none()
    if issue is None:
        return Response(status_code=404)

    if not await set_monitoring(
        session,
        issue,
        wanted=issue.status != IssueStatus.WANTED or issue.manual_skip,
        expected=request.headers.get("X-Pullbox-Expected-Status"),
    ):
        return Response(status_code=409)
    await session.commit()

    issue_reading_views = {
        issue.id: await _issue_reading_view(
            session, user_id=user.id, issue=issue, reader_enabled=get_settings().reader_enabled
        )
    }

    return _templates().TemplateResponse(
        request,
        "partials/issue_row.html",
        _ctx(
            request,
            user,
            issue=issue,
            series=issue.series,
            issue_actions={issue.id: await detail_state(session, issue.id)},
            issue_reading_views=issue_reading_views,
        ),
    )


@issue_router.get(
    "/htmx/issues/{issue_id}/search-results",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def htmx_issue_search_results(
    request: Request,
    issue_id: int,
    user: AuthenticatedUser,
    session: DbSession,
    retry_source: Annotated[str | None, Query(max_length=64)] = None,
    retry_log_id: Annotated[int | None, Query(gt=0)] = None,
    release_selection: Annotated[str | None, Query(max_length=512)] = None,
) -> Response:
    """Return interactive search results as an HTML partial (HTMX)."""
    from pullbox.api.v1.issues import (
        _record_manual_search,
        _run_issue_search,
    )

    discovery = await _release_issue_context(session, issue_id, release_selection)
    issue = await session.get(Issue, issue_id)
    if issue is None:
        return Response(status_code=404)

    bundle = await _run_issue_search(
        session,
        issue_id,
        include_download_clients=False,
        retry_source=retry_source,
        retry_log_id=retry_log_id,
    )
    await _release_issue_context(session, issue_id, release_selection)
    issue_ctx = await search_view.action_context(session, bundle.target)
    failures = source_failures(bundle.outcome, bundle.runtime)

    # The AirDC++ stream needs its own originating row even without indexers.
    record = bundle.runtime is not None
    if not record and get_settings().airdcpp_enabled:
        registry = get_airdcpp_supervisor_registry()
        if registry is not None and get_airdcpp_search_coordinator() is not None:
            record = bool(await load_airdcpp_search_clients(session, registry))
    search_log = await _record_manual_search(session, bundle) if record else None

    logger.info(
        "htmx_issue_search_results",
        issue_id=issue_id,
        matched=len(bundle.matched_items),
        rejected=len(bundle.rejected_items),
        search_time_ms=bundle.search_time_ms,
    )

    log_id = search_log.id if search_log else None
    rows = [
        search_view.release_row(
            item.model_dump(),
            issue=issue_ctx,
            rejected=rejected,
            search_log_id=log_id,
            release_selection=discovery,
        )
        for rejected, items in ((False, bundle.matched_items), (True, bundle.rejected_items))
        for item in items
    ]
    return _templates().TemplateResponse(
        request,
        "partials/issue_search_results.html",
        _ctx(
            request,
            user,
            rows=rows,
            failures=failures,
            partial=bool(failures or (search_log and search_log.details.get("source_warnings"))),
            search_time_ms=bundle.search_time_ms,
            search_log_id=log_id,
            dc=False,
        ),
        headers={"Cache-Control": "no-store"},
    )


@issue_router.post("/htmx/series/{series_id}/delete", include_in_schema=False)
async def htmx_delete_series(
    request: Request,
    series_id: int,
    user: AuthenticatedUser,
    session: DbSession,
    preview_token: DeletionToken,
) -> Response:
    """Delete a series, optionally removing files and/or folder from disk."""
    body = await request.json()
    delete_files: bool = body.get("delete_files", False)
    delete_folder: bool = body.get("delete_folder", False)
    trash_dir = None
    if delete_files or delete_folder:
        trash_dir = await resolve_configured_utility_trash_dir(
            session, expected_trash_enabled=body.get("expected_trash_enabled")
        )

    from pullbox.core.exceptions import NotFoundError

    review = await DeleteScope.series([series_id]).confirm(
        session, user.id, preview_token, delete_files=delete_files, delete_folder=delete_folder
    )
    try:
        await SeriesService.delete(
            session,
            series_id,
            delete_files=delete_files,
            delete_folder=delete_folder,
            trash_dir=trash_dir,
            review=review,
        )
        await session.flush()
    except NotFoundError:
        pass

    return RedirectResponse(url="/series", status_code=302)


@issue_router.post("/htmx/series/{series_id}/alternate-names", include_in_schema=False)
async def htmx_add_alternate_name(
    request: Request,
    series_id: int,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Add an alternate name to a series."""
    form = await request.form()
    name = str(form.get("name", "")).strip()
    if not name:
        return Response(status_code=400)

    series = await session.get(Series, series_id)
    if series is None:
        return Response(status_code=404)

    current = list(series.alternate_names) if series.alternate_names else []
    if name not in current:
        current.append(name)
        series.alternate_names = current

    return _templates().TemplateResponse(
        request,
        "partials/series_detail_alternate_names_list.html",
        _ctx(request, user, series=series),
    )


@issue_router.delete("/htmx/series/{series_id}/alternate-names/{name}", include_in_schema=False)
async def htmx_remove_alternate_name(
    request: Request,
    series_id: int,
    name: str,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Remove an alternate name from a series."""
    decoded_name = unquote(name)

    series = await session.get(Series, series_id)
    if series is None:
        return Response(status_code=404)

    current = list(series.alternate_names) if series.alternate_names else []
    if decoded_name in current:
        current.remove(decoded_name)
        series.alternate_names = current

    return _templates().TemplateResponse(
        request,
        "partials/series_detail_alternate_names_list.html",
        _ctx(request, user, series=series),
    )


@issue_router.get(
    "/htmx/series/{series_id}/issues",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def htmx_series_issues(
    request: Request,
    series_id: int,
    user: AuthenticatedUser,
    session: DbSession,
    issue_status: str | None = Query(None),
    page: int = Query(1, ge=1),
    issue_sort: str = Query("-issue_number"),
) -> Response:
    """Return the series issues panel partial for HTMX polling."""
    series = await session.get(
        Series,
        series_id,
        options=[load_only(Series.title, Series.year_start, Series.monitored, Series.comicvine_id)],
    )
    if series is None:
        return Response(status_code=404)

    issues_ctx = await load_series_issues_context(
        session,
        series_id,
        issue_status,
        page,
        user_id=user.id,
        sort=issue_sort,
    )

    version = _issues_version(series, user.id, issues_ctx, request)
    if request.headers.get("X-Pullbox-Issues-Version") == version:
        return Response(status_code=204, headers={"Cache-Control": "private, no-store"})

    return _templates().TemplateResponse(
        request,
        "partials/series_issues_bundle.html",
        _ctx(request, user, series=series, issues_version=version, **issues_ctx),
    )
