"""Utilities UI routes and tab partials."""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import Row, case, func, literal, not_, select
from sqlalchemy.exc import IntegrityError
from starlette.responses import Response

from pullbox.api.deps import AuthenticatedUser, DbSession, InteractiveOperatorUser
from pullbox.config import get_settings
from pullbox.core.exceptions import NotFoundError, ValidationError
from pullbox.core.issue_numbers import format_issue_number, parse_issue_number_text
from pullbox.core.scheduler_history import run_history
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryRoot
from pullbox.models.publisher import Publisher
from pullbox.models.series import Series
from pullbox.services import (
    character_discovery,
    character_enrichment,
    character_matches,
    character_reconciliation,
    checksum_reconciliation,
    creator_matches,
    enrichment_jobs,
    imprint_reconciliation,
    language_reconciliation,
    library_sync,
    metadata_cache_admin,
    metadata_conflicts,
    publication_apply,
    publication_previews,
    publication_reconciliation,
    publisher_reconciliation,
    publisher_relationships,
)
from pullbox.services.library_artwork import CoverQueue
from pullbox.services.metadata_baselines import MetadataBaselineConflictError
from pullbox.services.metadata_enrichment import (
    PAGE_SIZE,
    EnrichmentCatalog,
    EnrichmentFields,
    apply_series_enrichment,
    locg_cache_enabled,
    preview_series_enrichment,
)
from pullbox.services.scheduled_activity import SWEEPS, task_url
from pullbox.ui.metadata_job_details import metadata_exceptions
from pullbox.utilities import export_catalog, report_previews
from pullbox.utilities.history_cleanup import history_policies
from pullbox.utilities.job_outcomes import history_partial_clause as _utility_history_partial_clause
from pullbox.utilities.job_outcomes import job_url, result_url
from pullbox.utilities.job_queue_state import TERMINAL_STATES as _UTILITY_HISTORY_TERMINAL_STATES
from pullbox.utilities.job_responses import active_queue, job_to_response, queue_stats
from pullbox.utilities.models import JobState, UtilityJob
from pullbox.utilities.saved_previews import Order as PreviewOrder
from pullbox.utilities.saved_previews import Result as PreviewResult
from pullbox.utilities.saved_previews import saved_analysis

page_router = APIRouter()
htmx_router = APIRouter()

_UTILITY_TOOL_COUNT = 11
_UTILITY_HISTORY_PER_PAGE = 25
_UTILITY_HISTORY_SORT_OPTIONS = {"job", "status", "items", "completed_at"}
_UTILITY_HISTORY_STATUS_OPTIONS = {"completed", "partial", "failed", "cancelled", "rolled_back"}

_UTILITY_EXPORT_FIELD_GROUPS = export_catalog.field_groups()
_UTILITY_EXPORT_DEFAULT_FIELDS = [
    "series_title",
    "publisher",
    "series_year_start",
    "series_status",
    "series_comicvine_id",
    "issue_number_text",
    "issue_title",
    "issue_status",
    "release_date",
    "file_path",
    "file_size",
    "file_format",
]

_GetTemplates = Callable[[], Jinja2Templates]
_BuildContext = Callable[..., dict[str, object]]
_LoadSystemConfigValues = Callable[[DbSession, Sequence[str]], Awaitable[dict[str, str]]]
_ResolveUtilityBrowsePaths = Callable[[dict[str, str]], dict[str, str]]
_BuildRenameTemplates = Callable[[Mapping[str, str]], dict[str, str]]

_get_templates: _GetTemplates | None = None
_build_context: _BuildContext | None = None
_load_system_config_values: _LoadSystemConfigValues | None = None
_resolve_utility_browse_paths: _ResolveUtilityBrowsePaths | None = None
_build_rename_templates: _BuildRenameTemplates | None = None


def configure_utilities_routes(
    *,
    get_templates: _GetTemplates,
    build_context: _BuildContext,
    load_system_config_values: _LoadSystemConfigValues,
    resolve_utility_browse_paths: _ResolveUtilityBrowsePaths,
    build_rename_templates: _BuildRenameTemplates,
) -> None:
    """Provide shared UI runtime dependencies from the facade module."""
    global _get_templates
    global _build_context
    global _load_system_config_values
    global _resolve_utility_browse_paths
    global _build_rename_templates
    _get_templates = get_templates
    _build_context = build_context
    _load_system_config_values = load_system_config_values
    _resolve_utility_browse_paths = resolve_utility_browse_paths
    _build_rename_templates = build_rename_templates


def _templates() -> Jinja2Templates:
    if _get_templates is None:
        msg = "utilities routes have not been configured with templates"
        raise RuntimeError(msg)
    return _get_templates()


def _ctx(request: Request, user: object | None = None, **kwargs: object) -> dict[str, object]:
    if _build_context is None:
        msg = "utilities routes have not been configured with a context builder"
        raise RuntimeError(msg)
    context: Mapping[str, object] = _build_context(request, user, **kwargs)
    return dict(context)


async def _config_values(session: DbSession, keys: Sequence[str]) -> dict[str, str]:
    if _load_system_config_values is None:
        msg = "utilities routes have not been configured with config loading"
        raise RuntimeError(msg)
    return await _load_system_config_values(session, keys)


def _browse_paths(configs: dict[str, str]) -> dict[str, str]:
    if _resolve_utility_browse_paths is None:
        msg = "utilities routes have not been configured with browse path resolution"
        raise RuntimeError(msg)
    return _resolve_utility_browse_paths(configs)


def _rename_templates(configs: Mapping[str, str]) -> dict[str, str]:
    if _build_rename_templates is None:
        msg = "utilities routes have not been configured with rename template building"
        raise RuntimeError(msg)
    return _build_rename_templates(configs)


def _normalize_utility_history_sort(sort: str | None) -> str:
    requested = (sort or "-completed_at").strip()
    desc = requested.startswith("-")
    field = requested[1:] if desc else requested
    if field not in _UTILITY_HISTORY_SORT_OPTIONS:
        return "-completed_at"
    return f"-{field}" if desc else field


def _normalize_utility_history_status(status: str | None) -> str:
    requested = (status or "").strip().lower()
    return requested if requested in _UTILITY_HISTORY_STATUS_OPTIONS else ""


def _utility_history_filters(status: str) -> list[Any]:
    filters: list[Any] = [UtilityJob.state.in_(_UTILITY_HISTORY_TERMINAL_STATES)]
    partial_clause = _utility_history_partial_clause()
    if status == "partial":
        filters.append(partial_clause)
    elif status == "completed":
        filters.extend([UtilityJob.state == JobState.COMPLETED, not_(partial_clause)])
    elif status == "failed":
        filters.append(UtilityJob.state == JobState.FAILED)
    elif status == "cancelled":
        filters.append(UtilityJob.state == JobState.CANCELLED)
    elif status == "rolled_back":
        filters.append(UtilityJob.state == JobState.ROLLED_BACK)
    return filters


def _get_utility_history_order_by(sort: str) -> list[Any]:
    desc = sort.startswith("-")
    field = sort[1:] if desc else sort
    partial_clause = _utility_history_partial_clause()
    status_order = case(
        (partial_clause, 1),
        (UtilityJob.state == JobState.COMPLETED, 0),
        (UtilityJob.state == JobState.FAILED, 2),
        (UtilityJob.state == JobState.CANCELLED, 3),
        (UtilityJob.state == JobState.ROLLED_BACK, 4),
        else_=99,
    )
    completed_expr = func.coalesce(UtilityJob.completed_at, UtilityJob.created_at)

    primary: Any
    if field == "job":
        primary = func.lower(UtilityJob.display_name)
    elif field == "status":
        primary = status_order
    elif field == "items":
        primary = func.coalesce(UtilityJob.total_items, 0)
    else:
        primary = completed_expr

    ordered = primary.desc().nullslast() if desc else primary.asc().nullslast()
    return [ordered, completed_expr.desc().nullslast(), UtilityJob.id.desc()]


def _utility_history_status_label(status_key: str, state: str | None) -> str:
    labels = {
        "partial": "Partial",
        "completed": "Completed",
        "failed": "Failed",
        "cancelled": "Cancelled",
        "rolled_back": "Rolled Back",
    }
    return labels.get(status_key, str(state or "").replace("_", " ").title())


def _utility_history_status_pill_class(status_key: str) -> str:
    classes = {
        "partial": "pill-warning",
        "completed": "pill-success",
        "failed": "pill-error",
        "cancelled": "pill-neutral",
        "rolled_back": "pill-info",
    }
    return classes.get(status_key, "pill-neutral")


def _utility_history_timestamp_label(value: str | None) -> str:
    """Format utility timestamp strings using the shared display preferences."""
    if not value:
        return ""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)

    from pullbox.core.display_time import (
        format_datetime,
        get_cached_display_settings,
        get_display_timezone,
    )
    from pullbox.core.timezone import get_timezone

    settings = get_cached_display_settings()
    tz = get_display_timezone(db_value=str(settings.get("timezone", "browser"))) or get_timezone()
    return format_datetime(
        parsed,
        timezone=tz,
        date_format=str(settings.get("date_format", "MMM DD, YYYY")),
        time_format=str(settings.get("time_format", "24h")),
        show_seconds=bool(settings.get("show_seconds", False)),
        show_timezone=bool(settings.get("show_timezone", True)),
        show_ampm=bool(settings.get("show_ampm", True)),
    )


def _utility_job_payload(job: UtilityJob, *, can_rollback: bool = False) -> dict[str, object]:
    summary = job_to_response(job)
    status_key = summary.outcome
    return {
        **summary.model_dump(),
        "result_url": result_url(job),
        "is_preview": saved_analysis(job) is not None,
        "completed_at_label": _utility_history_timestamp_label(job.completed_at),
        "history_status_key": status_key,
        "history_status_label": _utility_history_status_label(status_key, job.state),
        "history_status_pill_class": _utility_history_status_pill_class(status_key),
        "can_rollback": can_rollback,
    }


async def load_utility_history_context(
    session: DbSession,
    *,
    status: str = "",
    sort: str = "-completed_at",
    requested_page: int = 1,
    job_id: str = "",
) -> dict[str, object]:
    """Return server-sorted, paginated utility history context."""
    normalized_status = "" if job_id else _normalize_utility_history_status(status)
    normalized_sort = _normalize_utility_history_sort(sort)
    filters = _utility_history_filters(normalized_status)
    total_history_jobs = int(
        (await session.scalar(select(func.count()).select_from(UtilityJob).where(*filters))) or 0
    )
    total_pages = max(
        1,
        (total_history_jobs + _UTILITY_HISTORY_PER_PAGE - 1) // _UTILITY_HISTORY_PER_PAGE,
    )
    ordering = _get_utility_history_order_by(normalized_sort)
    if job_id:
        ranked = (
            select(UtilityJob.id, func.row_number().over(order_by=ordering).label("position"))
            .where(*filters)
            .subquery()
        )
        position = await session.scalar(select(ranked.c.position).where(ranked.c.id == job_id))
        if position:
            requested_page = 1 + (position - 1) // _UTILITY_HISTORY_PER_PAGE
    page = max(1, min(requested_page, total_pages))
    offset = (page - 1) * _UTILITY_HISTORY_PER_PAGE

    jobs_result = await session.execute(
        select(UtilityJob)
        .where(*filters)
        .order_by(*ordering)
        .limit(_UTILITY_HISTORY_PER_PAGE)
        .offset(offset)
    )
    jobs = list(jobs_result.scalars().all())
    job_ids = [job.id for job in jobs]

    policies = await history_policies(session, jobs)
    clearable_jobs_total = int(
        (
            await session.scalar(
                select(func.count())
                .select_from(UtilityJob)
                .where(UtilityJob.state.in_(_UTILITY_HISTORY_TERMINAL_STATES))
            )
        )
        or 0
    )

    history_jobs = [
        {
            **_utility_job_payload(job, can_rollback=policies[job.id].can_rollback),
            "history_protection": policies[job.id].reason,
            "deletion_blocked": policies[job.id].blocked,
        }
        for job in jobs
    ]
    # Scheduler history is separately retained and cannot be cleared or rolled back as a job.
    scheduled_runs: list[dict[str, Any]] = []
    if page == 1 and not job_id:
        summaries = await run_history(session, list(SWEEPS))
        for task_id, rows in summaries.items():
            for run in rows:
                key = "partial" if run.status == "review" else run.status
                if normalized_status and key != normalized_status:
                    continue
                scheduled_runs.append(
                    {
                        "name": SWEEPS[task_id],
                        "url": task_url(task_id),
                        "status": run.status,
                        "summary": run.summary,
                        "completed": run.ended.timestamp(),
                        "completed_label": _utility_history_timestamp_label(run.ended.isoformat()),
                        "pill": _utility_history_status_pill_class(key),
                    }
                )
        scheduled_runs.sort(key=lambda row: row["completed"], reverse=True)
    return {
        "scheduled_runs": scheduled_runs,
        "history_jobs": history_jobs,
        "focus_job_id": job_id if job_id in job_ids else "",
        "job_missing": bool(job_id and job_id not in job_ids),
        "utility_history_status": normalized_status,
        "history_sort": normalized_sort,
        "page": page,
        "total_pages": total_pages,
        "total_history_jobs": total_history_jobs,
        "clearable_jobs_total": clearable_jobs_total,
    }


async def load_utility_queue_snapshot(
    session: DbSession,
) -> tuple[list[dict[str, object]], dict[str, int]]:
    """Return the same active work as the polling endpoint."""
    snapshot = await active_queue(session)
    return [job.model_dump() for job in snapshot.jobs], snapshot.stats.model_dump()


async def load_utility_queue_stats(session: DbSession) -> dict[str, int]:
    """Return utility queue summary counts without hydrating job payloads."""
    return (await queue_stats(session)).model_dump()


async def _load_utilities_context(
    request: Request,
    user: object,
    session: DbSession,
    *,
    tab: str,
    utility_history_status: str = "",
    history_sort: str = "-completed_at",
    history_page: int = 1,
    job_id: str = "",
) -> dict[str, object]:
    valid_tabs = ("utilities", "queue", "history")
    if tab not in valid_tabs:
        tab = "utilities"
    ctx = _ctx(request, user, tab=tab)
    initial_jobs: list[dict[str, object]] = []
    if tab == "queue":
        initial_jobs, initial_stats = await load_utility_queue_snapshot(session)
    else:
        initial_stats = await load_utility_queue_stats(session)
    ctx["initial_stats"] = initial_stats
    ctx["utilities_tool_count"] = _UTILITY_TOOL_COUNT
    if tab == "queue":
        ctx["initial_jobs"] = initial_jobs
        ctx["focus_job_id"] = job_id
    if tab == "history":
        ctx.update(
            await load_utility_history_context(
                session,
                status=utility_history_status,
                sort=history_sort,
                requested_page=history_page,
                job_id=job_id,
            )
        )
    return ctx


@page_router.get("/utilities", response_class=HTMLResponse, include_in_schema=False)
async def utilities_page(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
    tab: str = Query("utilities"),
    utility_history_status: str = Query(""),
    sort: str = Query("-completed_at"),
    page: int = Query(1, ge=1),
    job_id: str = "",
) -> Response:
    """Render the utilities page with overview and job queue tabs."""
    if tab == "queue" and job_id:
        # The worker may have finished while the notification was open.
        job = await session.get(UtilityJob, job_id)
        if job and job.is_terminal:
            return RedirectResponse(job_url(job), status_code=303)
        if not job:
            tab = "history"
    ctx = await _load_utilities_context(
        request,
        user,
        session,
        tab=tab,
        utility_history_status=utility_history_status,
        history_sort=sort,
        history_page=page,
        job_id=job_id,
    )

    if request.headers.get("HX-Request"):
        if tab == "history" and request.headers.get("HX-Target") == "utilities-history-section":
            return _templates().TemplateResponse(
                request,
                "partials/utilities_history_section_bundle.html",
                ctx,
            )
        return _templates().TemplateResponse(
            request,
            "partials/utilities_content_bundle.html",
            ctx,
        )

    return _templates().TemplateResponse(request, "pages/utilities.html", ctx)


@page_router.get("/utilities/converter", response_class=HTMLResponse, include_in_schema=False)
async def utilities_converter(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Render the file converter form page."""
    configs = await _config_values(session, ["utility_trash_folder"])
    utility_browse_paths = _browse_paths(configs)
    return _templates().TemplateResponse(
        request,
        "pages/utilities_converter.html",
        _ctx(
            request,
            user,
            utility_trash_folder=utility_browse_paths["trash_folder"],
            utility_trash_folder_browse_path=utility_browse_paths["trash_folder"],
        ),
    )


@page_router.get("/utilities/mass-convert", response_class=HTMLResponse, include_in_schema=False)
async def utilities_mass_convert(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Render the mass convert workflow page."""
    configs = await _config_values(session, ["utility_trash_folder"])
    utility_browse_paths = _browse_paths(configs)
    return _templates().TemplateResponse(
        request,
        "pages/utilities_mass_convert.html",
        _ctx(
            request,
            user,
            utility_trash_folder=utility_browse_paths["trash_folder"],
            utility_trash_folder_browse_path=utility_browse_paths["trash_folder"],
        ),
    )


@page_router.get("/utilities/mass-rename", response_class=HTMLResponse, include_in_schema=False)
async def utilities_mass_rename(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Render the mass rename workflow page."""
    configs = await _config_values(
        session,
        [
            "series_folder_template",
            "comic_file_template",
            "annual_file_template",
            "non_standard_file_template",
            "single_non_standard_file_template",
            "replace_illegal_characters",
            "colon_replacement",
        ],
    )
    rename_templates = _rename_templates(configs)
    library_roots_result = await session.execute(
        select(LibraryRoot.path).where(LibraryRoot.enabled.is_(True)).order_by(LibraryRoot.id)
    )
    allowed_browse_roots = [row[0] for row in library_roots_result.all() if row[0]]
    return _templates().TemplateResponse(
        request,
        "pages/utilities_mass_rename.html",
        _ctx(
            request,
            user,
            rename_templates=rename_templates,
            allowed_browse_roots=allowed_browse_roots,
        ),
    )


@page_router.get("/utilities/integrity", response_class=HTMLResponse, include_in_schema=False)
async def utilities_integrity(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Render the integrity checker workflow page."""
    configs = await _config_values(session, ["utility_trash_folder"])
    utility_browse_paths = _browse_paths(configs)
    return _templates().TemplateResponse(
        request,
        "pages/utilities_integrity.html",
        _ctx(
            request,
            user,
            utility_trash_folder=utility_browse_paths["trash_folder"],
            utility_trash_folder_browse_path=utility_browse_paths["trash_folder"],
        ),
    )


@page_router.get("/utilities/db-check", response_class=HTMLResponse, include_in_schema=False)
async def utilities_db_check(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
    check: str | None = Query(default=None),
) -> Response:
    """Render the DB check & cleanup workflow page."""
    roots = await session.scalars(
        select(LibraryRoot.path).where(LibraryRoot.enabled.is_(True)).order_by(LibraryRoot.id)
    )
    root_options = [(path, path) for path in roots if path]
    configs = await _config_values(session, ["comics_directory"])
    return _templates().TemplateResponse(
        request,
        "pages/utilities_db_check.html",
        _ctx(
            request,
            user,
            db_check_default_root=root_options[0][0]
            if root_options
            else configs.get("comics_directory", ""),
            db_check_roots=root_options,
            db_check_initial_optimize=check == "optimize",
        ),
    )


@page_router.get("/utilities/permissions", response_class=HTMLResponse, include_in_schema=False)
async def utilities_permissions(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Render the recursive library permissions workflow page."""
    roots_result = await session.execute(
        select(LibraryRoot.id, LibraryRoot.name, LibraryRoot.path)
        .where(LibraryRoot.enabled.is_(True))
        .order_by(LibraryRoot.id)
    )
    library_roots = [
        {"id": row[0], "name": row[1] or f"Root {row[0]}", "path": row[2]}
        for row in roots_result.all()
        if row[2]
    ]
    return _templates().TemplateResponse(
        request,
        "pages/utilities_permissions.html",
        _ctx(request, user, library_roots=library_roots),
    )


@page_router.get("/utilities/export", response_class=HTMLResponse, include_in_schema=False)
async def utilities_export(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Render the export library workflow page."""
    configs = await _config_values(session, ["utility_export_folder"])
    utility_browse_paths = _browse_paths(configs)
    export_folder = (
        configs.get("utility_export_folder", "") or utility_browse_paths["export_folder"]
    )
    return _templates().TemplateResponse(
        request,
        "pages/utilities_export.html",
        _ctx(
            request,
            user,
            utility_export_folder=export_folder,
            utility_export_folder_browse_path=utility_browse_paths["export_folder"],
            export_field_groups=_UTILITY_EXPORT_FIELD_GROUPS,
            export_default_fields=_UTILITY_EXPORT_DEFAULT_FIELDS,
            export_scopes=export_catalog.SCOPES,
            export_record_counts=await export_catalog.record_counts(session),
        ),
    )


async def _enrichment_filters(request: Request) -> tuple[EnrichmentFields, EnrichmentCatalog]:
    # Only omitted filters mean all. Blank or repeated values must not widen a preview.
    data = request.query_params if request.method == "GET" else await request.form()
    if "online_source" in data and (
        request.method != "POST"
        or request.url.path != _ENRICHMENT + "/selected"
        or len(data.getlist("online_source")) != 1
    ):
        raise HTTPException(422, "Online lookup is only available for selected issues.")

    def selection(key: str) -> str:
        values = data.getlist(key)
        if not values:
            return "all"
        if len(values) != 1 or not isinstance(values[0], str) or len(values[0]) > 180:
            raise HTTPException(422, "Invalid enrichment selection.")
        return values[0]

    try:
        fields = EnrichmentFields.parse(
            selection("groups"),
            mode=selection("refresh_mode") if "refresh_mode" in data else "missing",
        )
        catalog = EnrichmentCatalog(selection("catalog"))
    except ValueError as exc:
        raise HTTPException(
            422, "Choose a local catalog and at least one valid field group."
        ) from exc
    if catalog == EnrichmentCatalog.COMICVINE and fields.keys == ("ratings",):
        raise HTTPException(422, "Choose GCD Local or include cached results for Content rating.")
    if catalog == EnrichmentCatalog.COMICVINE and set(fields.keys) <= {"ratings", "appearances"}:
        raise HTTPException(422, "Choose GCD Local or include cached results for appearances.")
    return fields, catalog


@page_router.get("/utilities/enrich-metadata", response_class=HTMLResponse, include_in_schema=False)
async def utilities_enrichment(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
    q: str = Query("", max_length=500),
    by: enrichment_jobs.EnrichmentScope = "series",
    runs: enrichment_jobs.RunFilter = "all",
    series_id: int | None = Query(None, gt=0, le=2**63 - 1),
    page: int = Query(1, ge=1, le=2**31 - 1),
    owned_only: bool = Query(False),
) -> Response:
    """Estimate scopes from the library. Only an explicit preview reads catalogs."""
    fields, catalog = await _enrichment_filters(request)
    query = q.strip()
    by_publisher = by == "publisher"
    matches: list[Row[Any]] = []
    history = None
    preview = None
    error = None
    status = 200
    if by == "library":
        if (
            query
            or series_id is not None
            or page != 1
            or "publisher_id" in request.query_params
            or "issue_ids" in request.query_params
            or len(request.query_params.getlist("by")) != 1
        ):
            raise HTTPException(422, "Choose Entire library without a narrower search.")
        # One estimate across all series, not the sum of the visible publisher page.
        matches = list(
            await session.execute(
                select(
                    literal(0).label("id"),
                    literal("Entire library").label("title"),
                    func.count(Series.id.distinct()).label("series_total"),
                    func.count(Issue.id).label("issue_total"),
                    func.count(Issue.id)
                    .filter(Issue.status == IssueStatus.OWNED)
                    .label("owned_total"),
                )
                .select_from(Series)
                .outerjoin(Issue, Issue.series_id == Series.id)
                .having(func.count(Series.id) > 0)
            )
        )
    elif by_publisher:
        if series_id is not None:
            raise HTTPException(422, "Choose either a series or a publisher.")
        publishers = (
            select(
                Publisher.id,
                Publisher.name.label("title"),
                func.count(Series.id.distinct()).label("series_total"),
                func.count(Issue.id).label("issue_total"),
                func.count(Issue.id).filter(Issue.status == IssueStatus.OWNED).label("owned_total"),
            )
            .join(Series, Series.publisher_id == Publisher.id)
            .outerjoin(Issue, Issue.series_id == Series.id)
            .group_by(Publisher.id, Publisher.name)
            .order_by(Publisher.name, Publisher.id)
            .offset((page - 1) * PAGE_SIZE)
            .limit(PAGE_SIZE + 1)
        )
        if query:
            publishers = publishers.where(Publisher.name.icontains(query, autoescape=True))
        matches = list(await session.execute(publishers))
    elif series_id is not None:
        # The preview releases its read transaction before consulting local catalogs.
        if user in session:
            session.expunge(user)
        try:
            async with asyncio.timeout(15):
                preview = await preview_series_enrichment(
                    session, series_id, page, owned_only=owned_only, fields=fields, catalog=catalog
                )
        except NotFoundError:
            status = 404
            error = "This series is no longer in your library. Search for another series."
        except ValueError:
            error = "Could not verify this selection. Check the series and its links, then retry."
        except TimeoutError:
            error = "The local catalogs took too long to respond. Nothing changed. Try again."
    elif query:
        matches = list(
            await session.execute(
                select(
                    Series.id,
                    Series.title,
                    Series.year_start,
                    Publisher.name.label("publisher"),
                    select(func.count(Issue.id))
                    .where(Issue.series_id == Series.id)
                    .scalar_subquery()
                    .label("issue_total"),
                    select(func.count(Issue.id))
                    .where(Issue.series_id == Series.id, Issue.status == IssueStatus.OWNED)
                    .scalar_subquery()
                    .label("owned_total"),
                )
                .outerjoin(Publisher, Publisher.id == Series.publisher_id)
                .where(Series.title.icontains(query, autoescape=True))
                .order_by(Series.title, Series.year_start, Series.id)
                .offset((page - 1) * PAGE_SIZE)
                .limit(PAGE_SIZE + 1)
            )
        )
    elif getattr(request.state, "auth_method", None) != "api_key":
        history = await enrichment_jobs.run_history(session, user.id, runs, page)
    return _templates().TemplateResponse(
        request,
        "pages/utilities_enrichment.html",
        _ctx(
            request,
            user,
            query=query,
            series_id=series_id,
            owned_only=owned_only,
            fields=fields,
            field_groups=fields.groups,
            series_groups=[
                key
                for key in fields.groups
                if EnrichmentFields((key,), fields.mode).includes_series
            ],
            catalog=catalog,
            catalog_options=[(c.value, c.label) for c in EnrichmentCatalog],
            locg_cache_enabled=locg_cache_enabled(),
            matches=matches[:PAGE_SIZE],
            by_publisher=by_publisher,
            online_options=await enrichment_jobs.online_options(session)
            if matches and by == "series"
            else {},
            whole_library=by == "library",
            selection_limit=enrichment_jobs.MAX_SELECTED_ISSUES,
            linked_counts=await enrichment_jobs.linked_issue_counts(
                session,
                [row.id for row in matches[:PAGE_SIZE]],
                owned_only=owned_only,
                by=by,
            ),
            run_history=history,
            run_timestamp=_utility_history_timestamp_label,
            preview=preview,
            preview_token=preview.confirmation(user.id)
            if preview and preview.proposal_count
            else None,
            error=error,
            page=page,
            page_size=PAGE_SIZE,
            has_next=page * PAGE_SIZE < preview.issue_count
            if preview
            else len(matches) > PAGE_SIZE,
        ),
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


_ARTWORK = "/utilities/rebuild-cover-cache"


_SYNC_URL = "/utilities/synchronize-metadata"


@page_router.get(_SYNC_URL, response_class=HTMLResponse, include_in_schema=False)
async def synchronize_metadata(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    run: str | None = Query(None, pattern="^[0-9a-f]{32}$"),
    page: int = Query(1, ge=1, lt=2**31),
    result: PreviewResult = "all",
) -> Response:
    snapshot = recent = None
    rows: list[dict[str, Any]] = []
    live = False
    if run:
        try:
            snapshot = await library_sync.open_page(session, user.id, run, page=page, result=result)
            rows, live = await library_sync.results(session, snapshot)
        except ValueError as exc:
            raise HTTPException(404, "Preview unavailable. Start a new preview.") from exc
    else:
        recent = await library_sync.SYNC.find(session, user.id)
    return _templates().TemplateResponse(
        request,
        "pages/utilities_synchronize.html",
        _ctx(
            request,
            user,
            base=_SYNC_URL,
            recent=recent,
            snapshot=snapshot,
            rows=rows,
            query=json.loads(snapshot.job.config)["query"] if snapshot else "",
            progress_link=job_url(snapshot.job) if snapshot else "",
            live=live,
            token=snapshot.confirmation() if snapshot and snapshot.digest else "",
            page=page,
            size=library_sync.PAGE_SIZE,
            result=result,
        ),
        headers={"Cache-Control": "no-store"},
    )


@page_router.post(_SYNC_URL + "/preview", include_in_schema=False)
async def preview_synchronization(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    query: Annotated[str, Form(max_length=500)] = "",
    destination: Annotated[library_sync.Destination, Form()] = "both",
    refresh_run: Annotated[str | None, Form(pattern="^[0-9a-f]{32}$")] = None,
    reconcile_run: Annotated[str | None, Form(pattern="^[0-9a-f]{32}$")] = None,
) -> Response:
    from pullbox.utilities.router import _get_manager, _schedule_dispatch

    manager = _get_manager()
    try:
        job = await library_sync.enqueue(
            session,
            user.id,
            user.username,
            query,
            destination=destination,
            refresh_run=refresh_run,
            reconcile_run=reconcile_run,
        )
    except ValueError as exc:
        raise HTTPException(404, "Saved records unavailable. Start a new preview.") from exc
    url = result_url(job)
    assert url
    await session.commit()
    _schedule_dispatch(manager)
    if request.headers.get("HX-Request"):
        return Response(headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


@page_router.post(_SYNC_URL + "/apply", include_in_schema=False)
async def apply_synchronization(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    run: Annotated[str, Form(pattern="^[0-9a-f]{32}$")],
    token: Annotated[str, Form(max_length=1024)],
    selected: Annotated[list[str] | None, Form()] = None,
    page: Annotated[int, Form(ge=1, lt=2**31)] = 1,
    result: Annotated[PreviewResult, Form()] = "all",
) -> Response:
    from pullbox.utilities.router import _get_manager, _schedule_dispatch

    manager = _get_manager()
    try:
        await library_sync.queue_writes(
            session, user.id, user.username, run, token, selected or [], page=page, result=result
        )
        await session.commit()
    except (ValueError, ValidationError, IntegrityError):
        await session.rollback()
        return HTMLResponse(
            "Nothing was queued. Select eligible files from a current preview "
            "and check for an active import.",
            headers={"Cache-Control": "no-store"},
        )
    _schedule_dispatch(manager)
    url = f"{_SYNC_URL}?run={run}&result=applied"
    if request.headers.get("HX-Request"):
        return Response(headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


_RECONCILE_URL = "/utilities/reconcile-metadata"


async def _reconciliation_page(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    *,
    preview: Literal["publishers", "languages"] | None = None,
    report: report_previews.Publishers | report_previews.Languages | None = None,
    applied: int | None = None,
    applied_relationships: int | None = None,
    applied_imprints: int | None = None,
    applied_languages: int | None = None,
    character_page: int | None = None,
    checksums: bool = False,
    baselines: bool = False,
    checksum_error: str = "",
    applied_checksums: int | None = None,
    applied_publications: int | None = None,
    publication_error: str = "",
    conflict_run: str | None = None,
    conflict_page: int = 1,
    conflict_result: PreviewResult = "all",
    publication_page: int | None = None,
    publication_q: str = "",
    publication_run: str | None = None,
    publication_result: PreviewResult = "all",
    publication_order: PreviewOrder = "asc",
    error: str = "",
) -> Response:
    plan = relationships = imprints = None
    if isinstance(report, report_previews.Publishers):
        plan, relationships, imprints = report.names, report.relationships, report.imprints
    elif preview == "publishers":
        # Imprint proposals depend on the relationship report for the same selection.
        plan = await publisher_reconciliation.preview(session)
        relationships = await publisher_relationships.preview(session)
        imprints = await imprint_reconciliation.preview(session, relationships)
    languages = await language_reconciliation.preview(session) if preview == "languages" else None
    if isinstance(report, report_previews.Languages):
        languages = report.languages
    characters = None
    character_error = ""
    if character_page:
        try:
            characters = await character_reconciliation.preview(session, page=character_page)
        except MetadataBaselineConflictError:
            character_error = (
                "Pullbox could not verify saved character metadata. No changes were made."
            )
    checksum_items = None
    if checksums:
        try:
            rows = await checksum_reconciliation.preview(session, manual=baselines)
            checksum_items = [(row, row.confirmation(user.id)) for row in rows]
        except ValidationError:
            checksum_error = (
                "An import is writing to the library. Review checksums after it finishes."
            )
    conflicts = recent_conflicts = None
    conflict_rows = []
    if conflict_run:
        try:
            conflicts = await metadata_conflicts.open_page(
                session, user.id, conflict_run, page=conflict_page, result=conflict_result
            )
            conflict_rows = metadata_conflicts.receipts(conflicts)
        except ValueError as exc:
            raise HTTPException(404, "Preview unavailable. Start a new preview.") from exc
    else:
        recent_conflicts = await metadata_conflicts.CONFLICTS.find(session, user.id)
    publications = saved = recent = None
    publication_token = ""
    if publication_run:
        try:
            saved = await publication_previews.open_page(
                session,
                user.id,
                publication_run,
                page=publication_page or 1,
                result=publication_result,
                order=publication_order,
            )
        except ValueError as exc:
            raise HTTPException(404, "Preview unavailable. Start a new preview.") from exc
        job = saved.snapshot.job
        if job.state == JobState.COMPLETED and not job.failed_items and not job.skipped_items:
            publications = saved.plan
            publication_token = saved.token
    elif publication_page:
        # Existing bookmarks keep their read-only, page-scoped preview.
        publications = await publication_reconciliation.preview(
            session, page=publication_page, query=publication_q
        )
        if publications.ready_codes:
            publication_token = publication_apply.confirmation(publications, user.id)
    else:
        recent = await publication_previews.latest(session, user.id)
    headers = {"Cache-Control": "no-store"}
    if preview and request.method == "POST" and request.headers.get("HX-Request"):
        # Apply returns the current library, not the original historical snapshot.
        headers["HX-Replace-Url"] = f"{_RECONCILE_URL}?preview={preview}"
    return _templates().TemplateResponse(
        request,
        "pages/utilities_reconciliation.html",
        _ctx(
            request,
            user,
            plan=plan,
            relationships=relationships,
            imprints=imprints,
            publications=publications,
            saved_publication=saved,
            conflicts=conflicts,
            recent_conflicts=recent_conflicts,
            conflict_rows=conflict_rows,
            conflict_scope=json.loads(conflicts.job.config)["query"] if conflicts else "",
            conflict_token=conflicts.confirmation() if conflicts and conflicts.digest else "",
            conflict_page=conflict_page,
            conflict_size=metadata_conflicts.PAGE_SIZE,
            conflict_result=conflict_result,
            recent_publication=recent,
            publication_token=publication_token,
            applied_publications=applied_publications,
            publication_error=publication_error,
            imprint_token=imprints.confirmation(user.id)
            if imprints and imprints.ready_codes
            else "",
            applied_imprints=applied_imprints,
            languages=languages,
            characters=characters,
            character_error=character_error,
            language_token=languages.confirmation(user.id)
            if languages and languages.ready_ids
            else "",
            applied_languages=applied_languages,
            checksum_items=checksum_items,
            manual_baselines=baselines,
            checksum_error=checksum_error,
            applied_checksums=applied_checksums,
            relationship_token=relationships.confirmation(user.id)
            if relationships and relationships.ready_ids
            else "",
            applied_relationships=applied_relationships,
            preview_token=plan.confirmation(user.id)
            if plan and (plan.ready or plan.spellings)
            else "",
            applied=applied,
            error=error,
        ),
        headers=headers,
    )


@page_router.get(_RECONCILE_URL, response_class=HTMLResponse, include_in_schema=False)
async def reconcile_metadata(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    preview: Literal["publishers", "languages"] | None = None,
    conflict_run: str | None = Query(None, pattern="^[0-9a-f]{32}$"),
    conflict_page: int = Query(1, ge=1, lt=2**31),
    conflict_result: PreviewResult = "all",
    publication_page: int | None = Query(None, ge=1, lt=2**31),
    publication_q: str = Query("", max_length=500),
    publication_run: str | None = Query(None, pattern="^[0-9a-f]{32}$"),
    publication_result: PreviewResult = "all",
    publication_order: PreviewOrder = "asc",
    character_page: int | None = Query(None, ge=1, lt=2**31),
    checksums: bool = False,
    baselines: bool = False,
) -> Response:
    return await _reconciliation_page(
        request,
        user,
        session,
        preview=preview,
        conflict_run=conflict_run,
        conflict_page=conflict_page,
        conflict_result=conflict_result,
        publication_page=publication_page,
        publication_q=publication_q,
        publication_run=publication_run,
        publication_result=publication_result,
        publication_order=publication_order,
        character_page=character_page,
        checksums=checksums,
        baselines=baselines,
    )


@page_router.post(
    _RECONCILE_URL + "/checksums", response_class=HTMLResponse, include_in_schema=False
)
async def confirm_legacy_checksums(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    checksum: Annotated[list[str], Form()],
    baselines: Annotated[bool, Form()] = False,
) -> Response:
    if user in session:
        session.expunge(user)
    try:
        count = await checksum_reconciliation.apply(session, user.id, checksum, manual=baselines)
        await session.commit()
    except (ValueError, ValidationError, IntegrityError):
        await session.rollback()
        return await _reconciliation_page(
            request,
            user,
            session,
            checksum_error="The review expired or a file could not be verified. "
            "Nothing was changed. Review the checksums again.",
        )
    return await _reconciliation_page(request, user, session, applied_checksums=count)


@page_router.post(_RECONCILE_URL, response_class=HTMLResponse, include_in_schema=False)
async def apply_publisher_reconciliation(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    preview_token: Annotated[str, Form(min_length=1, max_length=512)],
    selected: Annotated[list[str], Form()],
    confirmed_spelling: Annotated[str | None, Form(max_length=64)] = None,
) -> Response:
    if user in session:
        session.expunge(user)
    try:
        applied = await publisher_reconciliation.apply(
            session, user.id, preview_token, selected, confirmed_spelling=confirmed_spelling
        )
        await session.commit()
    except (ValueError, IntegrityError):
        await session.rollback()
        return await _reconciliation_page(
            request,
            user,
            session,
            preview="publishers",
            error=(
                "Nothing was changed. The preview expired or the library changed. "
                "Review the new preview before applying."
            ),
        )
    return await _reconciliation_page(request, user, session, preview="publishers", applied=applied)


@page_router.post(
    _RECONCILE_URL + "/relationships", response_class=HTMLResponse, include_in_schema=False
)
async def apply_publisher_relationships(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    preview_token: Annotated[str, Form(min_length=1, max_length=512)],
    selected: Annotated[list[int], Form()],
) -> Response:
    if user in session:
        session.expunge(user)
    try:
        count = await publisher_relationships.apply(session, user.id, preview_token, selected)
        await session.commit()
    except (ValueError, IntegrityError):
        await session.rollback()
        return await _reconciliation_page(
            request,
            user,
            session,
            preview="publishers",
            error=(
                "Nothing was changed. Pullbox could not verify the selected publisher "
                "relationships. Review the current preview before applying."
            ),
        )
    return await _reconciliation_page(
        request, user, session, preview="publishers", applied_relationships=count
    )


@page_router.post(
    _RECONCILE_URL + "/imprints", response_class=HTMLResponse, include_in_schema=False
)
async def apply_imprints(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    preview_token: Annotated[str, Form(min_length=1, max_length=512)],
    selected: Annotated[list[str], Form()],
) -> Response:
    if user in session:
        session.expunge(user)
    try:
        count = await imprint_reconciliation.apply(session, user.id, preview_token, selected)
        await session.commit()
    except (ValueError, IntegrityError):
        await session.rollback()
        return await _reconciliation_page(
            request,
            user,
            session,
            preview="publishers",
            error=(
                "Nothing was changed. The imprint preview expired or the selected records "
                "could not be verified. Review the new preview before applying."
            ),
        )
    return await _reconciliation_page(
        request, user, session, preview="publishers", applied_imprints=count
    )


@page_router.post(
    _RECONCILE_URL + "/languages", response_class=HTMLResponse, include_in_schema=False
)
async def apply_languages(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    preview_token: Annotated[str, Form(min_length=1, max_length=512)],
    selected: Annotated[list[str], Form()],
) -> Response:
    if user in session:
        session.expunge(user)
    try:
        count = await language_reconciliation.apply(session, user.id, preview_token, selected)
        await session.commit()
    except (ValueError, IntegrityError):
        await session.rollback()
        return await _reconciliation_page(
            request,
            user,
            session,
            preview="languages",
            error=(
                "Nothing was changed. The language preview expired or the selected series "
                "could not be verified. Review the new preview before applying."
            ),
        )
    return await _reconciliation_page(
        request, user, session, preview="languages", applied_languages=count
    )


@page_router.post(_RECONCILE_URL + "/conflicts/preview", include_in_schema=False)
async def preview_metadata_conflicts(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    conflict_q: Annotated[str, Form(max_length=500)] = "",
    refresh_run: Annotated[str | None, Form(pattern="^[0-9a-f]{32}$")] = None,
) -> Response:
    from pullbox.utilities.router import _get_manager, _schedule_dispatch

    manager = _get_manager()
    if refresh_run:
        try:
            job = await metadata_conflicts.from_refresh(
                session, user.id, user.username, refresh_run
            )
        except ValueError as exc:
            raise HTTPException(404, "Refresh results unavailable. Start a new preview.") from exc
    else:
        job = await metadata_conflicts.CONFLICTS.enqueue(
            session, user.id, user.username, conflict_q
        )
    url = result_url(job)
    assert url
    await session.commit()
    _schedule_dispatch(manager)
    if request.headers.get("HX-Request"):
        return Response(headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


@page_router.post(_RECONCILE_URL + "/conflicts/resolve", include_in_schema=False)
async def resolve_metadata_conflicts(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    conflict_run: Annotated[str, Form(pattern="^[0-9a-f]{32}$")],
    conflict_token: Annotated[str, Form(max_length=1024)],
    selected: Annotated[list[str] | None, Form()] = None,
    conflict_page: Annotated[int, Form(ge=1, lt=2**31)] = 1,
    conflict_result: Annotated[PreviewResult, Form()] = "all",
) -> Response:
    choices = [code for code in selected or [] if code]
    try:
        if not choices:
            raise ValueError("No choices")
        receipt_page, target = await metadata_conflicts.resolve(
            session,
            user.id,
            conflict_run,
            conflict_token,
            choices,
            page=conflict_page,
            result=conflict_result,
        )
        await session.commit()
    except (ValueError, ValidationError, IntegrityError, NotFoundError, OSError):
        await session.rollback()
        await session.refresh(user)
        return await _reconciliation_page(
            request,
            user,
            session,
            conflict_run=conflict_run,
            conflict_page=conflict_page,
            conflict_result=conflict_result,
            error="Library decision not saved. Choose at least one field."
            if not choices
            else (
                "Library decision not saved. The selection expired or the evidence changed. "
                "Start a new preview."
            ),
        )
    url = (
        f"{_RECONCILE_URL}?conflict_run={conflict_run}&conflict_page={receipt_page}"
        f"#metadata-conflict-{target}"
    )
    if request.headers.get("HX-Request"):
        return Response(headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


@page_router.post(_RECONCILE_URL + "/publications/preview", include_in_schema=False)
async def preview_publications(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    publication_q: Annotated[str, Form(max_length=500)] = "",
) -> Response:
    from pullbox.utilities.router import _get_manager, _schedule_dispatch

    manager = _get_manager()
    job = await publication_previews.enqueue(session, user.id, user.username, publication_q)
    url = result_url(job)
    assert url is not None
    await session.commit()
    _schedule_dispatch(manager)
    if request.headers.get("HX-Request"):
        return Response(headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


@page_router.post(
    _RECONCILE_URL + "/publications", response_class=HTMLResponse, include_in_schema=False
)
async def apply_publications(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    preview_token: Annotated[str, Form(min_length=1, max_length=512)],
    selected: Annotated[list[str], Form()],
    publication_page: Annotated[int, Form(ge=1, lt=2**31)],
    publication_q: Annotated[str, Form(max_length=500)] = "",
    publication_run: Annotated[str | None, Form(pattern="^[0-9a-f]{32}$")] = None,
    publication_result: Annotated[PreviewResult, Form()] = "all",
    publication_order: Annotated[PreviewOrder, Form()] = "asc",
) -> Response:
    if user in session:
        session.expunge(user)
    error = ""
    applied = None
    try:
        if publication_run:
            count = await publication_previews.apply(
                session,
                user.id,
                publication_run,
                preview_token,
                selected,
                page=publication_page,
                result=publication_result,
                order=publication_order,
            )
        else:
            count = await publication_apply.apply(
                session,
                user.id,
                preview_token,
                selected,
                query=publication_q,
                page=publication_page,
            )
        await session.commit()
        applied = count
    except (ValueError, IntegrityError):
        await session.rollback()
        error = (
            "Nothing was changed. The preview expired or Pullbox could not verify the selection. "
            "Start a new preview and review the current publication details."
        )
    return await _reconciliation_page(
        request,
        user,
        session,
        publication_page=publication_page,
        publication_q=publication_q,
        applied_publications=applied,
        publication_error=error,
        publication_run=publication_run,
        publication_result=publication_result,
        publication_order=publication_order,
    )


_CACHE_URL = "/utilities/metadata-cache"


@page_router.post("/utilities/analysis/{kind}", include_in_schema=False)
async def start_analysis(
    kind: str,
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    series_id: Annotated[int | None, Form(gt=0, lt=2**63)] = None,
    online: Annotated[bool, Form()] = False,
    include_skipped: Annotated[bool, Form()] = False,
    q: Annotated[str, Form(max_length=500)] = "",
    page: Annotated[int, Form(gt=0, lt=2**31)] = 1,
) -> Response:
    from pullbox.utilities.router import _get_manager, _schedule_dispatch

    spec = report_previews.REPORTS.get(kind)
    if not spec:
        raise HTTPException(404, "Unknown preview.")
    options = {}
    if kind == "covers":
        if not series_id:
            raise HTTPException(422, "Select a series.")
        _cover_queue(request)
        options = dict(
            series_id=series_id, online=online, include_skipped=include_skipped, q=q, page=page
        )
    manager = _get_manager()
    job = await spec.enqueue(session, user.id, user.username, options=options)
    url = result_url(job)
    assert url is not None
    await session.commit()
    _schedule_dispatch(manager)
    if request.headers.get("HX-Request"):
        return Response(headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


@page_router.get("/utilities/analysis/{kind}/{key}", include_in_schema=False)
async def view_analysis(
    kind: str,
    key: str,
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    poll: bool = False,
) -> Response:
    spec = report_previews.REPORTS.get(kind)
    job = await spec.find(session, user.id, key) if spec else None
    if job is None:
        raise HTTPException(404, "Preview unavailable. Start a new preview.")
    if poll:
        return (
            Response(headers={"HX-Refresh": "true"})
            if job.is_terminal
            else Response(status_code=204)
        )
    if not job.is_terminal or job.state != JobState.COMPLETED or job.failed_items:
        return _templates().TemplateResponse(
            request,
            "pages/utility_analysis.html",
            _ctx(request, user, job=job, detail_url=job_url(job)),
        )
    try:
        report = await report_previews.read(session, job)
    except ValueError as exc:
        raise HTTPException(409, "Preview unavailable. Start a new preview.") from exc
    if isinstance(report, (report_previews.Publishers, report_previews.Languages)):
        return await _reconciliation_page(request, user, session, report=report)
    if isinstance(report, report_previews.Cache):
        return _templates().TemplateResponse(
            request,
            "pages/metadata_cache.html",
            _ctx(
                request,
                user,
                metadata_cache=report.cache,
                notice="Saved cache analysis. Clearing uses the current cache.",
            ),
        )
    assert isinstance(report, report_previews.Covers)
    options = json.loads(job.config)["options"]
    status = await _cover_queue(request).status(report.sid)
    return _templates().TemplateResponse(
        request,
        "pages/rebuild_covers.html",
        _ctx(
            request,
            user,
            plan=report,
            status=status,
            query=options["q"],
            page=options["page"],
            url=_ARTWORK,
            changed=False,
            matches=[],
            has_next=False,
        ),
    )


@page_router.get(_CACHE_URL, response_class=HTMLResponse, include_in_schema=False)
async def manage_metadata_cache(
    request: Request, user: InteractiveOperatorUser, session: DbSession, cleared: str = ""
) -> Response:
    enabled = get_settings().metadata_locg_experimental_enabled
    report = await metadata_cache_admin.report(session, locg=enabled, detailed=False)
    # For larger caches avoid streaming every request key on page load.
    summary_only = report.count > 400
    if not summary_only:
        report = await metadata_cache_admin.report(session, locg=enabled)
    notice = ""
    if cleared == "expired":
        notice = "Expired metadata responses cleared."
    elif cleared == "obsolete":
        notice = "Obsolete metadata responses cleared."
    elif cleared in metadata_cache_admin.PROVIDERS:
        notice = f"{metadata_cache_admin.PROVIDERS[cleared][0]} metadata cache cleared."
    return _templates().TemplateResponse(
        request,
        "pages/metadata_cache.html",
        _ctx(request, user, metadata_cache=report, notice=notice, summary_only=summary_only),
    )


@page_router.post(_CACHE_URL, include_in_schema=False)
async def clear_metadata_cache(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    target: Annotated[str, Form(max_length=24)],
) -> Response:
    if target not in {"expired", "obsolete"} and target not in metadata_cache_admin.PROVIDERS:
        raise HTTPException(422, "Choose a metadata provider, expired or obsolete responses.")
    await metadata_cache_admin.clear(session, target)
    if target == "locg":
        from pullbox.api.v1.locg_links import configured_discovery

        if reader := configured_discovery(request):
            reader.clear_responses()
    elif target in metadata_cache_admin.PROVIDERS:
        if target == "comicvine":
            from pullbox.providers.metadata.comicvine import clear_search_responses

            clear_search_responses()
        if cache := getattr(request.app.state, "metadata_search_cache", None):
            cache.invalidate(metadata_cache_admin.PROVIDERS[target][1][0])
    url = f"{_CACHE_URL}?cleared={target}"
    if request.headers.get("HX-Request"):
        return Response(headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


def _cover_queue(request: Request) -> CoverQueue:
    worker = getattr(request.app.state, "cover_queue", None)
    if not isinstance(worker, CoverQueue):
        raise HTTPException(503, "Cover worker unavailable. Try again after startup.")
    return worker


@page_router.get(_ARTWORK, response_class=HTMLResponse, include_in_schema=False)
async def rebuild_covers(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    q: str = Query("", max_length=500),
    series_id: int | None = Query(None, gt=0, lt=2**63),
    page: int = Query(1, gt=0, lt=2**31),
    changed: bool = False,
    online: bool = False,
    include_skipped: bool = False,
) -> Response:
    worker = _cover_queue(request)
    plan = None
    status = None
    matches: Sequence[Row[int, str, int | None]] = []
    if series_id:
        try:
            status = await worker.status(series_id)
            if status and status["pending"]:
                online = status.get("online", True)
                include_skipped = status.get("include_skipped", True)
            plan = await worker.rebuild_preview(
                series_id, online=online, include_skipped=include_skipped
            )
        except LookupError as exc:
            raise HTTPException(404, "Series no longer available.") from exc
    else:
        matches = (
            await session.execute(
                select(Series.id, Series.title, Series.year_start)
                .where(Series.title.icontains(q.strip(), autoescape=True))
                .order_by(Series.sort_title, Series.id)
                .limit(21)
                .offset((page - 1) * 20)
            )
        ).all()
    return _templates().TemplateResponse(
        request,
        "pages/rebuild_covers.html",
        _ctx(
            request,
            user,
            plan=plan,
            status=status,
            matches=matches[:20],
            has_next=len(matches) > 20,
            query=q,
            page=page,
            changed=changed,
            url=_ARTWORK,
        ),
    )


@page_router.get(_ARTWORK + "/progress", response_class=HTMLResponse, include_in_schema=False)
async def cover_progress(
    request: Request, user: InteractiveOperatorUser, series_id: int = Query(gt=0, lt=2**63)
) -> Response:
    status = await _cover_queue(request).status(series_id)
    if not status or not status["pending"]:
        return Response(headers={"HX-Refresh": "true"})
    return _templates().TemplateResponse(
        request,
        "partials/cover_progress.html",
        _ctx(request, user, status=status, series_id=series_id, url=_ARTWORK, polling=True),
    )


@page_router.post(_ARTWORK, include_in_schema=False)
async def repair_covers(
    request: Request,
    user: InteractiveOperatorUser,
    series_id: Annotated[int, Form(gt=0, lt=2**63)],
    preview_token: Annotated[str, Form(max_length=64)] = "",
    online: Annotated[bool, Form()] = False,
    include_skipped: Annotated[bool, Form()] = False,
    action: Annotated[str, Form()] = "repair",
) -> Response:
    worker = _cover_queue(request)
    url = f"{_ARTWORK}?series_id={series_id}"
    if action == "cancel":
        await worker.cancel(series_id)
    elif action == "repair":
        if online:
            url += "&online=true"
        if include_skipped:
            url += "&include_skipped=true"
        try:
            plan = await worker.rebuild_preview(
                series_id, online=online, include_skipped=include_skipped
            )
        except LookupError as exc:
            raise HTTPException(404, "Series no longer available.") from exc
        if plan.token != preview_token or not await worker.enqueue(plan):
            url += "&changed=true"
    else:
        raise HTTPException(422, "Unknown cover action.")
    if request.headers.get("HX-Request"):
        return Response(headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


_ENRICHMENT = "/utilities/enrich-metadata"
_MATCHES = _ENRICHMENT + "/character-matches"
_CREATOR_MATCHES = _ENRICHMENT + "/creator-matches"
_OVERVIEWS = _ENRICHMENT + "/locg-overviews"


@page_router.get(_OVERVIEWS, response_class=HTMLResponse, include_in_schema=False)
async def overview_preview(
    request: Request, user: InteractiveOperatorUser, session: DbSession
) -> Response:
    from pullbox.core.metadata_proxy import locg_enabled
    from pullbox.services import locg_overview_plan, locg_overviews

    if not locg_cache_enabled():
        raise HTTPException(404)
    worker = getattr(request.app.state, "locg_overviews", None)
    job = await locg_overviews.latest(session)
    active = job is not None and not job.is_terminal
    return _templates().TemplateResponse(
        request,
        "pages/utilities_locg_overviews.html",
        _ctx(
            request,
            user,
            job=job,
            active=active,
            available=bool(worker and worker.reader and locg_enabled()),
            preview=None if active else await locg_overview_plan.plan(session),
            changed=request.query_params.get("changed") == "1",
        ),
    )


@page_router.post(_OVERVIEWS, include_in_schema=False)
async def retrieve_overviews(
    request: Request,
    user: InteractiveOperatorUser,
    preview_token: Annotated[str, Form(pattern=r"^[a-f0-9]{64}$")],
    addresses_only: Annotated[bool, Form()] = False,
) -> Response:
    worker = getattr(request.app.state, "locg_overviews", None)
    if not locg_cache_enabled() or worker is None:
        raise HTTPException(404)
    url = _OVERVIEWS
    try:
        await worker.enqueue(preview_token, user.username, addresses_only=addresses_only)
    except ValueError:
        url += "?changed=1"
    if request.headers.get("HX-Request"):
        return Response(headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


async def _open_enrichment_job(request: Request, session: DbSession, job: UtilityJob) -> Response:
    from pullbox.utilities.router import _get_manager, _schedule_dispatch

    url = f"{_ENRICHMENT}/jobs/{job.id}"
    dispatch = job.state == JobState.QUEUED
    await session.commit()
    if dispatch:
        _schedule_dispatch(_get_manager())
    if request.headers.get("HX-Request"):
        return Response(headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


@page_router.get(_MATCHES, response_class=HTMLResponse, include_in_schema=False)
@page_router.get(_CREATOR_MATCHES, response_class=HTMLResponse, include_in_schema=False)
@page_router.get(
    _ENRICHMENT + "/creator-credits", response_class=HTMLResponse, include_in_schema=False
)
@page_router.get(_ENRICHMENT + "/creators", response_class=HTMLResponse, include_in_schema=False)
@page_router.get(_ENRICHMENT + "/appearances", response_class=HTMLResponse, include_in_schema=False)
@page_router.get(_ENRICHMENT + "/characters", response_class=HTMLResponse, include_in_schema=False)
async def character_profile_preview(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    scope: Literal["series", "library"] = "series",
    source: character_discovery.DiscoverySource = "cached",
    mode: Literal["missing", "refresh"] = "missing",
    coverage: Literal["all", "missing"] = "all",
    view: character_matches.View = "suggested",
    series_id: int | None = Query(None, gt=0, lt=2**63),
    q: str = Query("", max_length=500),
    page: int = Query(1, ge=1, lt=2**31),
    review_page: int = Query(1, ge=1, lt=2**31),
) -> Response:
    params = request.query_params
    creator_credits = request.url.path.endswith("/creator-credits")
    creator_profiles = request.url.path.endswith("/creators")
    discovery = creator_credits or request.url.path.endswith("/appearances")
    reviewing_creators = request.url.path.endswith("/creator-matches")
    reviewing = reviewing_creators or request.url.path.endswith("/character-matches")
    allowed = {"scope", "series_id", "q", "page"}
    if discovery:
        allowed.add("source")
        if creator_credits:
            allowed.add("coverage")
        if source == "cached":
            allowed.add("review_page")
    elif creator_profiles:
        allowed.update(("source", "mode"))
        if "source" not in params:
            source = "gcd_local"
        if source not in ("gcd_local", "metron_api"):
            raise HTTPException(422, "Choose GCD Local or Metron for creator profiles.")
    elif reviewing:
        allowed.add("view")
    else:
        allowed.add("mode")
    if any(key not in allowed or len(params.getlist(key)) != 1 for key in params):
        raise HTTPException(422, "Choose one profile selection.")
    if (scope == "library" and series_id is not None) or (
        q and (series_id is not None or scope == "library")
    ):
        raise HTTPException(422, "Choose one series or the entire library.")
    plan: (
        character_discovery.DiscoveryPreview
        | character_enrichment.ProfilePreview
        | character_matches.Preview
        | creator_matches.Preview
        | None
    ) = None
    matches = []
    pages = 0
    if series_id is not None or scope == "library":
        try:
            if reviewing_creators:
                plan = await creator_matches.preview(session, series_id, user.id, page, view=view)
            elif reviewing:
                plan = await character_matches.preview(session, series_id, user.id, page, view=view)
            elif discovery:
                plan = await character_discovery.preview(
                    session,
                    series_id,
                    user.id,
                    page,
                    source,
                    review_page=review_page,
                    creators=creator_credits,
                    missing_coverage=coverage == "missing",
                )
            else:
                plan = await character_enrichment.preview(
                    session,
                    series_id,
                    user.id,
                    page,
                    refresh=mode == "refresh",
                    creator_source=source if creator_profiles else None,
                )
        except ValueError as exc:
            raise HTTPException(404, "Series not found.") from exc
        pages = plan.pages
    elif q.strip():
        match = Series.title.icontains(q.strip(), autoescape=True)
        total = await session.scalar(select(func.count(Series.id)).where(match)) or 0
        pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
        matches = list(
            await session.execute(
                select(Series.id, Series.title, Series.year_start)
                .where(match)
                .order_by(Series.sort_title, Series.id)
                .offset((page - 1) * PAGE_SIZE)
                .limit(PAGE_SIZE)
            )
        )
    return _templates().TemplateResponse(
        request,
        "pages/utilities_character_profiles.html",
        _ctx(
            request,
            user,
            character_profiles=not discovery and not reviewing and not creator_profiles,
            creator_credits=creator_credits,
            creator_profiles=creator_profiles,
            creator_source=source,
            character_matches=reviewing and not reviewing_creators,
            creator_matches=reviewing_creators,
            match_view=view,
            provider_labels=character_matches.LABELS,
            character_appearances=discovery and not creator_credits,
            discovery_sources=await character_discovery.options(session) if discovery else {},
            series_id=series_id,
            whole_library=scope == "library",
            query=q.strip(),
            matches=matches,
            plan=plan,
            page=page,
            pages=pages,
        ),
    )


@page_router.post(_MATCHES, include_in_schema=False)
@page_router.post(_CREATOR_MATCHES, include_in_schema=False)
async def decide_character_match(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    review_token: Annotated[str, Form(max_length=512)],
    action: Annotated[character_matches.Action, Form()],
) -> Response:
    if len((await request.form()).multi_items()) != 2 or request.query_params:
        raise HTTPException(422, "Submit only the reviewed match and decision.")
    creators = request.url.path.endswith("/creator-matches")
    decide = creator_matches.decide if creators else character_matches.decide
    kind = "creator" if creators else "character"
    try:
        sid, page, view = await decide(session, user.id, review_token, action)
        await session.commit()
    except (ValueError, IntegrityError) as exc:
        await session.rollback()
        message = "This match changed or the review expired. Reload to review the current evidence."
        if request.headers.get("HX-Request"):
            return HTMLResponse(
                f'<p class="text-sm text-pb-warning" role="alert">{message}</p>',
                headers={"HX-Retarget": f"#{kind}-match-status", "HX-Reswap": "innerHTML"},
            )
        raise HTTPException(409, message) from exc
    scope = f"series_id={sid}" if sid else "scope=library"
    destination = f"{_CREATOR_MATCHES if creators else _MATCHES}?{scope}&view={view}&page={page}"
    if not request.headers.get("HX-Request"):
        return RedirectResponse(destination, status_code=303)
    plan = (
        await creator_matches.preview(session, sid, user.id, page, view=view)
        if creators
        else await character_matches.preview(session, sid, user.id, page, view=view)
    )
    return _templates().TemplateResponse(
        request,
        f"partials/{kind}_matches.html",
        _ctx(
            request,
            user,
            plan=plan,
            series_id=sid,
            match_view=view,
            provider_labels=character_matches.LABELS,
            page=page,
            decision=action,
        ),
        headers={"HX-Replace-Url": destination},
    )


@page_router.post(_ENRICHMENT + "/appearances", include_in_schema=False)
@page_router.post(_ENRICHMENT + "/creator-credits", include_in_schema=False)
@page_router.post(_ENRICHMENT + "/creators", include_in_schema=False)
@page_router.post(_ENRICHMENT + "/characters", include_in_schema=False)
async def start_character_profiles(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    preview_token: Annotated[str, Form(max_length=512)],
) -> Response:
    from pullbox.utilities.router import _get_manager

    if len((await request.form()).multi_items()) != 1 or request.query_params:
        raise HTTPException(422, "Submit only the reviewed profile selection.")
    try:
        queue = (
            character_discovery.queue
            if request.url.path.endswith(("/appearances", "/creator-credits"))
            else character_enrichment.queue
        )
        job = await queue(
            session,
            _get_manager(),
            user.id,
            user.username,
            preview_token,
            creators=request.url.path.endswith(("/creators", "/creator-credits")),
        )
    except (ValueError, IntegrityError) as exc:
        await session.rollback()
        message = (
            "This preview expired or the selection or provider settings changed. Preview again."
        )
        if request.headers.get("HX-Request"):
            return HTMLResponse(f'<p class="text-sm text-pb-warning" role="alert">{message}</p>')
        raise HTTPException(409, message) from exc
    return await _open_enrichment_job(request, session, job)


@page_router.get(_ENRICHMENT + "/issues", response_class=HTMLResponse, include_in_schema=False)
async def enrichment_issue_choices(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
    series_id: int = Query(..., gt=0, le=2**63 - 1),
    owned_only: bool = Query(False),
    term: str = Query("", max_length=150),
    page: int = Query(1, ge=1, le=2**31 - 1),
) -> Response:
    """Browse one page of library issues without opening any provider catalog."""
    query = select(
        Issue.id, Issue.issue_number_text, Issue.issue_number, Issue.title, Issue.status
    ).where(Issue.series_id == series_id)
    if owned_only:
        query = query.where(Issue.status == IssueStatus.OWNED)
    term = term.strip()
    if term:
        number = term.removeprefix("#").strip()
        try:
            # A suffix like 1E is valid, but never expand exponents in free-form search text.
            if re.search(r"[eE].*\d", number):
                raise ValueError("Not an issue designation.")
            numeric, exact = parse_issue_number_text(number)
        except ValueError:
            match = Issue.issue_number_text.icontains(term, autoescape=True)
        else:
            match = func.lower(Issue.issue_number_text) == exact.casefold()
            if exact == format_issue_number(numeric):
                match = match | (
                    Issue.issue_number_text.is_(None) & (Issue.issue_number == numeric)
                )
        if not term.startswith("#"):
            match = match | Issue.title.icontains(term, autoescape=True)
        query = query.where(match)
    rows = (
        await session.execute(
            query.order_by(Issue.issue_number, Issue.issue_number_text, Issue.id)
            .offset((page - 1) * PAGE_SIZE)
            .limit(PAGE_SIZE + 1)
        )
    ).all()
    return _templates().TemplateResponse(
        request,
        "partials/enrichment_issue_choices.html",
        _ctx(
            request,
            user,
            choices=rows[:PAGE_SIZE],
            page=page,
            has_next=len(rows) > PAGE_SIZE,
            format_number=format_issue_number,
            selection_limit=enrichment_jobs.MAX_SELECTED_ISSUES,
        ),
        headers={"Cache-Control": "no-store"},
    )


@page_router.post(_ENRICHMENT + "/selected", include_in_schema=False)
async def preview_selected_issues(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    series_id: Annotated[int, Form(gt=0, le=2**63 - 1)],
    issue_ids: Annotated[
        list[int], Form(min_length=1, max_length=enrichment_jobs.MAX_SELECTED_ISSUES)
    ],
    owned_only: Annotated[bool, Form()] = False,
    online_source: Annotated[str, Form(max_length=32)] = "",
) -> Response:
    from pullbox.utilities.router import _get_manager

    fields, catalog = await _enrichment_filters(request)
    try:
        job = await enrichment_jobs.queue_preview(
            session,
            _get_manager(),
            series_id,
            user.id,
            user.username,
            issue_ids=issue_ids,
            owned_only=owned_only,
            fields=fields,
            catalog=catalog,
            online_source=online_source,
        )
    except enrichment_jobs.InvalidOnlineSelectionError as exc:
        if request.headers.get("HX-Request"):
            return HTMLResponse(
                '<p class="text-sm text-pb-warning" role="alert">'
                "This API is unavailable. Reload or turn off online lookup.</p>"
            )
        raise HTTPException(422, str(exc)) from exc
    except ValueError:
        job = None
    if job is None:
        message = "The selection changed. Search again and reselect the issues. No run was started."
        if request.headers.get("HX-Request"):
            return HTMLResponse(f'<p class="text-sm text-pb-warning" role="alert">{message}</p>')
        raise HTTPException(409, message)
    return await _open_enrichment_job(request, session, job)


@page_router.post(_ENRICHMENT + "/publisher", include_in_schema=False)
async def preview_publisher(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    publisher_id: Annotated[int, Form(gt=0, le=2**63 - 1)],
    owned_only: Annotated[bool, Form()] = False,
) -> Response:
    return await _preview_collection(request, user, session, publisher_id, owned_only)


@page_router.post(_ENRICHMENT + "/library", include_in_schema=False)
async def preview_library(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    owned_only: Annotated[bool, Form()],
) -> Response:
    # A missing publisher, issue list or filter must never expand a narrower request.
    form = await request.form()
    if (
        form.getlist("scope") != ["library"]
        or len(form.getlist("owned_only")) != 1
        or "groups" not in form
        or "catalog" not in form
        or any(key in form for key in ("series_id", "publisher_id", "issue_ids", "q"))
    ):
        raise HTTPException(422, "Choose Entire library and confirm the filters before previewing.")
    return await _preview_collection(request, user, session, None, owned_only)


async def _preview_collection(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    publisher_id: int | None,
    owned_only: bool,
) -> Response:
    from pullbox.utilities.router import _get_manager

    fields, catalog = await _enrichment_filters(request)
    job = await enrichment_jobs.queue_collection_preview(
        session,
        _get_manager(),
        publisher_id,
        user.id,
        user.username,
        owned_only=owned_only,
        fields=fields,
        catalog=catalog,
    )
    if job is None:
        message = "No library records match this selection. Check the filters and try again."
        if request.headers.get("HX-Request"):
            return HTMLResponse(f'<p class="text-sm text-pb-warning" role="alert">{message}</p>')
        raise HTTPException(409, message)
    return await _open_enrichment_job(request, session, job)


@page_router.post(_ENRICHMENT + "/whole", include_in_schema=False)
async def preview_whole_series(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    series_id: Annotated[int, Form(gt=0, le=2**63 - 1)],
    owned_only: Annotated[bool, Form()] = False,
) -> Response:
    from pullbox.utilities.router import _get_manager

    fields, catalog = await _enrichment_filters(request)
    try:
        job = await enrichment_jobs.queue_preview(
            session,
            _get_manager(),
            series_id,
            user.id,
            user.username,
            owned_only=owned_only,
            fields=fields,
            catalog=catalog,
        )
    except ValueError as exc:
        raise HTTPException(404, "Series no longer available.") from exc
    if job is None:
        url = f"{_ENRICHMENT}?series_id={series_id}"
        if owned_only:
            url += "&owned_only=true"
        if fields.managed:
            url += "&refresh_mode=managed"
        if fields.value != "all":
            url += f"&groups={fields.value}"
        if catalog != EnrichmentCatalog.ALL:
            url += f"&catalog={catalog.value}"
        if request.headers.get("HX-Request"):
            return Response(headers={"HX-Redirect": url})
        return RedirectResponse(url, status_code=303)
    return await _open_enrichment_job(request, session, job)


@page_router.get(
    _ENRICHMENT + "/jobs/{job_id}", response_class=HTMLResponse, include_in_schema=False
)
async def enrichment_job(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    job_id: str,
    page: int = Query(1, ge=1, le=2**31 - 1),
    result: enrichment_jobs.ResultFilter = "all",
) -> Response:
    job = await enrichment_jobs.owned_job(session, job_id, user.id)
    if job is None:
        raise HTTPException(404, "Enrichment job not found.")
    return _templates().TemplateResponse(
        request,
        "partials/enrichment_job.html"
        if request.headers.get("HX-Target") == "enrichment-job"
        else "pages/utilities_enrichment_job.html",
        _ctx(
            request,
            user,
            run_timestamp=_utility_history_timestamp_label,
            **await enrichment_jobs.job_view(session, job, page, result),
        ),
        headers={"Cache-Control": "no-store", "Vary": "HX-Target"},
    )


@page_router.post(_ENRICHMENT + "/jobs/{job_id}/{action}", include_in_schema=False)
async def control_enrichment_job(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    job_id: str,
    action: str,
    preview_token: Annotated[str, Form(max_length=512)] = "",
    source_item: Annotated[str, Form(max_length=64)] = "",
    source_page: Annotated[str, Form(max_length=2048)] = "",
    result: enrichment_jobs.ResultFilter = "all",
    page: int = Query(1, ge=1, le=2**31 - 1),
) -> Response:
    from pullbox.utilities.router import _get_manager

    manager = _get_manager()
    job = await enrichment_jobs.owned_job(session, job_id, user.id)
    if job is None:
        raise HTTPException(404, "Enrichment job not found.")
    controls = {
        "pause": manager.pause_job,
        "cancel": manager.cancel_job,
        "resume": manager.resume_job,
    }
    try:
        if action == "apply":
            job = await enrichment_jobs.queue_apply(
                session, manager, job, preview_token, user.username
            )
        elif action == "retry-deferred":
            job = await enrichment_jobs.queue_deferred_preview(session, manager, job, user.username)
        elif action == "recheck":
            job = await enrichment_jobs.queue_recheck(
                session, manager, job, user.username, source_item, source_page, result, page
            )
        elif action in controls:
            await controls[action](session, job_id)
        else:
            raise HTTPException(404, "Unknown job action.")
        return await _open_enrichment_job(request, session, job)
    except (ValueError, IntegrityError) as exc:
        await session.rollback()
        if action in ("retry-deferred", "recheck"):
            message = (
                "Could not recheck this selection. Reopen the original preview and try again."
                if action == "recheck"
                else "Could not retry these lookups. Reopen Deferred to check availability. "
                "If the selection changed, choose issues again."
            )
            if request.headers.get("HX-Request"):
                return HTMLResponse(
                    f'<p class="text-sm text-pb-warning" role="alert">{message}</p>'
                )
            raise HTTPException(409, message) from exc
        if request.headers.get("HX-Request"):
            return HTMLResponse(
                '<p class="text-sm text-pb-warning" role="alert">The run changed or your '
                "preview expired. Reload this page to review the latest results.</p>"
            )
        raise HTTPException(409, "Reload the job to check the current preview and status.") from exc


@page_router.post(
    "/utilities/enrich-metadata/apply", response_class=HTMLResponse, include_in_schema=False
)
async def apply_utilities_enrichment(
    request: Request,
    user: InteractiveOperatorUser,
    session: DbSession,
    series_id: Annotated[int, Form(gt=0, le=2**63 - 1)],
    page: Annotated[int, Form(ge=1, le=2**31 - 1)],
    preview_token: Annotated[str, Form(min_length=1, max_length=512)],
    q: Annotated[str, Form(max_length=500)] = "",
    owned_only: Annotated[bool, Form()] = False,
) -> Response:
    """Apply only the missing values reviewed on this page."""
    fields, catalog = await _enrichment_filters(request)
    if user in session:
        session.expunge(user)
    error = None
    applied = None
    try:
        async with asyncio.timeout(15):
            result = await apply_series_enrichment(
                session,
                series_id,
                page,
                user.id,
                preview_token,
                owned_only=owned_only,
                fields=fields,
                catalog=catalog,
            )
        await session.commit()
        applied = result
    except (ValueError, NotFoundError, IntegrityError):
        await session.rollback()
        error = "Nothing was saved. The preview expired or the library or catalog changed."
    except TimeoutError:
        await session.rollback()
        error = "Nothing was saved. Rechecking the local catalogs took too long."
    return _templates().TemplateResponse(
        request,
        "pages/utilities_enrichment.html",
        _ctx(
            request,
            user,
            query=q,
            series_id=series_id,
            owned_only=owned_only,
            fields=fields,
            field_groups=fields.groups,
            series_groups=[
                key
                for key in fields.groups
                if EnrichmentFields((key,), fields.mode).includes_series
            ],
            catalog=catalog,
            catalog_options=[(c.value, c.label) for c in EnrichmentCatalog],
            locg_cache_enabled=locg_cache_enabled(),
            matches=[],
            error=error,
            preview=applied,
            applied=applied is not None,
            page=page,
            page_size=PAGE_SIZE,
            has_next=applied is not None and page * PAGE_SIZE < applied.issue_count,
        ),
        headers={"Cache-Control": "no-store"},
    )


@htmx_router.get("/htmx/utilities/{tab}", response_class=HTMLResponse, include_in_schema=False)
async def htmx_utilities_tab(
    request: Request,
    tab: str,
    user: AuthenticatedUser,
    session: DbSession,
    utility_history_status: str = Query(""),
    sort: str = Query("-completed_at"),
    page: int = Query(1, ge=1),
) -> Response:
    """Load a utilities tab partial via HTMX."""
    return _templates().TemplateResponse(
        request,
        "partials/utilities_content_bundle.html",
        await _load_utilities_context(
            request,
            user,
            session,
            tab=tab,
            utility_history_status=utility_history_status,
            history_sort=sort,
            history_page=page,
        ),
    )


@htmx_router.get(
    "/htmx/utilities/jobs/{job_id}/detail",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def htmx_utility_history_job_detail(
    request: Request,
    job_id: str,
    user: InteractiveOperatorUser,
    session: DbSession,
) -> Response:
    """Render the heavy history job detail panel only when a row is expanded."""
    job = await session.get(UtilityJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Utility job not found")
    return _templates().TemplateResponse(
        request,
        "partials/utilities_history_job_detail.html",
        _ctx(
            request,
            user,
            detail_job=_utility_job_payload(job),
            exceptions=await metadata_exceptions(session, job),
        ),
    )


@htmx_router.get(
    "/htmx/utilities/jobs/{job_id}/exceptions", response_class=HTMLResponse, include_in_schema=False
)
async def htmx_metadata_exceptions(
    request: Request,
    job_id: str,
    user: InteractiveOperatorUser,
    session: DbSession,
    page: int = Query(1, ge=1, le=100_000),
) -> Response:
    job = await session.get(UtilityJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Utility job not found")
    return _templates().TemplateResponse(
        request,
        "partials/metadata_job_exceptions.html",
        _ctx(request, user, exceptions=await metadata_exceptions(session, job, page)),
    )
