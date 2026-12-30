"""Post-processing page and HTMX UI routes."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Protocol
from typing import cast as typing_cast

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import ColumnElement, and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload
from starlette.responses import Response

from pullbox.api.deps import AuthenticatedUser, DbSession
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.issue import Issue
from pullbox.models.library import FileFormat, LibraryFile
from pullbox.models.operation_progress import (
    OperationProgress,
    OperationProgressType,
)
from pullbox.models.series import Series
from pullbox.services.download_history_classification import (
    pending_direct_metadata_reviews,
    post_processing_history_clause,
    post_processing_success_clause,
)
from pullbox.services.download_history_classification import (
    post_processing_failure_clause as shared_post_processing_failure_clause,
)
from pullbox.services.history_identity import download_publications
from pullbox.services.post_processing_recovery import (
    history_cleanup_allowed,
    last_processing_reason,
    pending_file_review,
    registration_changed,
    retry_candidate,
)
from pullbox.ui.history_identity import edition_caption, history_match

router = APIRouter()

_POST_PROCESSING_HISTORY_PER_PAGE = 25
_POST_PROCESSING_RESULT_FILTERS = {"all", "imported", "failed"}
_POST_PROCESSING_FILTER_ALIASES = {"all", "active", "imported", "failed"}
_POST_PROCESSING_SORT_OPTIONS = {
    "title",
    "issue",
    "result",
    "client",
    "size",
    "completed_at",
}
_POST_PROCESSING_TABS = {"queue", "history"}


class _LoadPostProcessingLiveStatusMap(Protocol):
    def __call__(
        self,
        session: AsyncSession,
        active_items: Sequence[DownloadHistory],
    ) -> Awaitable[dict[int, dict[str, object]]]: ...


_GetTemplates = Callable[[], Jinja2Templates]
_BuildContext = Callable[..., dict[str, object]]
_DownloadClientLabel = Callable[[str], str]
_GetRecentPostProcessingCompletionIds = Callable[[], set[int]]

_get_templates: _GetTemplates | None = None
_build_context: _BuildContext | None = None
_download_client_label: _DownloadClientLabel | None = None
_get_recent_completion_ids: _GetRecentPostProcessingCompletionIds | None = None
_load_live_status_map: _LoadPostProcessingLiveStatusMap | None = None
_sidebar_badge_no_store_headers: Mapping[str, str] = {}


def configure_post_processing_routes(
    *,
    get_templates: _GetTemplates,
    build_context: _BuildContext,
    download_client_label: _DownloadClientLabel,
    get_recent_completion_ids: _GetRecentPostProcessingCompletionIds,
    load_live_status_map: _LoadPostProcessingLiveStatusMap,
    sidebar_badge_no_store_headers: Mapping[str, str],
) -> None:
    """Provide shared UI runtime dependencies from the facade module."""
    global _get_templates
    global _build_context
    global _download_client_label
    global _get_recent_completion_ids
    global _load_live_status_map
    global _sidebar_badge_no_store_headers
    _get_templates = get_templates
    _build_context = build_context
    _download_client_label = download_client_label
    _get_recent_completion_ids = get_recent_completion_ids
    _load_live_status_map = load_live_status_map
    _sidebar_badge_no_store_headers = sidebar_badge_no_store_headers


def _templates() -> Jinja2Templates:
    if _get_templates is None:
        msg = "post-processing routes have not been configured with templates"
        raise RuntimeError(msg)
    return _get_templates()


def _ctx(request: Request, user: object | None = None, **kwargs: object) -> dict[str, object]:
    if _build_context is None:
        msg = "post-processing routes have not been configured with a context builder"
        raise RuntimeError(msg)
    context: Mapping[str, object] = _build_context(request, user, **kwargs)
    return dict(context)


def _client_label(client_type: str) -> str:
    if _download_client_label is None:
        msg = "post-processing routes have not been configured with a client labeler"
        raise RuntimeError(msg)
    return _download_client_label(client_type)


def _recent_completion_ids() -> set[int]:
    if _get_recent_completion_ids is None:
        msg = "post-processing routes have not been configured with completion tracking"
        raise RuntimeError(msg)
    return _get_recent_completion_ids()


async def _live_status_map(
    session: AsyncSession,
    active_items: Sequence[DownloadHistory],
) -> dict[int, dict[str, object]]:
    if _load_live_status_map is None:
        msg = "post-processing routes have not been configured with live status loading"
        raise RuntimeError(msg)
    return await _load_live_status_map(session, active_items)


async def load_post_processing_client_options(
    session: AsyncSession,
    *,
    current_client: str | None,
) -> list[tuple[str, str]]:
    """Return client dropdown options for post-processing history."""
    result = await session.execute(
        select(DownloadHistory.download_client)
        .where(post_processing_history_clause())
        .distinct()
        .order_by(DownloadHistory.download_client)
    )
    options: list[tuple[str, str]] = [("", "All Clients")]
    seen_clients: set[str] = set()
    for client_value in result.scalars().all():
        normalized_value = (
            client_value.value
            if isinstance(client_value, DownloadClientType)
            else str(client_value)
        )
        if normalized_value in seen_clients:
            continue
        seen_clients.add(normalized_value)
        options.append((normalized_value, _client_label(normalized_value)))

    if current_client and current_client not in seen_clients:
        options.append((current_client, _client_label(current_client)))
    return options


def normalize_post_processing_result_filter(result_value: str | None) -> str:
    """Return a valid post-processing history result filter."""
    return result_value if result_value in _POST_PROCESSING_RESULT_FILTERS else "all"


def normalize_post_processing_tab(tab: str | None) -> str:
    """Return a valid post-processing page tab."""
    return tab if tab in _POST_PROCESSING_TABS else "queue"


def normalize_post_processing_filter_alias(filter_value: str | None) -> str:
    """Map legacy post-processing filter values onto the new result filter."""
    if filter_value not in _POST_PROCESSING_FILTER_ALIASES:
        return "all"
    if filter_value == "active":
        return "all"
    return normalize_post_processing_result_filter(filter_value)


def resolve_post_processing_result_filter(
    result_value: str | None,
    legacy_filter: str | None,
) -> str:
    """Resolve canonical and legacy query params into a current result filter."""
    if result_value is not None:
        return normalize_post_processing_result_filter(result_value)
    return normalize_post_processing_filter_alias(legacy_filter)


def normalize_post_processing_sort(sort: str | None) -> str:
    """Return a valid post-processing history sort key."""
    if not sort:
        return "-completed_at"

    sort_field = sort[1:] if sort.startswith("-") else sort
    if sort_field not in _POST_PROCESSING_SORT_OPTIONS:
        return "-completed_at"
    return sort


def post_processing_history_completed_expr() -> ColumnElement[datetime]:
    """Return the effective timestamp for post-processing history ordering."""
    return func.coalesce(
        DownloadHistory.imported_at,
        DownloadHistory.completed_at,
        DownloadHistory.updated_at,
    )


def get_post_processing_history_order_by(sort: str) -> list[ColumnElement[object]]:
    """Build ORDER BY clauses for post-processing history."""
    normalized_sort = normalize_post_processing_sort(sort)
    sort_desc = normalized_sort.startswith("-")
    sort_field = normalized_sort[1:] if sort_desc else normalized_sort

    result_sort = case(
        (DownloadHistory.imported_at.is_not(None), 0),
        (DownloadHistory.state == DownloadState.FAILED, 1),
        else_=2,
    )
    completed_expr = post_processing_history_completed_expr()

    sort_map: dict[str, list[object]] = {
        "title": [DownloadHistory.title],
        "issue": [
            func.lower(Series.sort_title),
            Issue.issue_number,
            func.coalesce(Issue.issue_number_text, ""),
        ],
        "result": [result_sort, completed_expr],
        "client": [DownloadHistory.download_client, completed_expr],
        "size": [DownloadHistory.file_size],
        "completed_at": [completed_expr],
    }
    sort_columns = sort_map.get(sort_field, [completed_expr])

    order_by: list[ColumnElement[object]] = []
    for col in sort_columns:
        column: ColumnElement[object] = col  # type: ignore[assignment]
        order_by.append(column.desc().nullslast() if sort_desc else column.asc().nullslast())
    order_by.append(DownloadHistory.id.desc())  # type: ignore[arg-type]
    return order_by


def post_processing_active_clause() -> ColumnElement[bool]:
    """Match downloads actively being post-processed."""
    return or_(
        DownloadHistory.state == DownloadState.POST_PROCESSING,
        and_(
            DownloadHistory.state == DownloadState.COMPLETED,
            DownloadHistory.imported_at.is_(None),
            DownloadHistory.downloaded_path.is_not(None),
        ),
    )


def get_recent_post_processing_completion_ids() -> set[int]:
    """Return IDs that should linger briefly in the queue after import completes."""
    from pullbox.tasks.download_task import get_all_post_processing_progress

    return {
        download_id
        for download_id, snapshot in get_all_post_processing_progress().items()
        if snapshot.state_tone == "success"
    }


def post_processing_imported_clause() -> ColumnElement[bool]:
    """Match downloads successfully imported into the library."""
    return post_processing_success_clause()


def post_processing_failed_clause() -> ColumnElement[bool]:
    """Match failed post-processing runs, excluding user-cancelled downloads."""
    return shared_post_processing_failure_clause()


async def _captions(session: AsyncSession, rows: Sequence[DownloadHistory]) -> dict[int, str]:
    return {
        iid: edition_caption(facts)
        for iid, facts in (await download_publications(session, rows)).items()
    }


async def load_post_processing_status_context(session: AsyncSession) -> dict[str, object]:
    """Load live status counts and active processing items for the post-processing page."""
    active_result = await session.execute(
        select(DownloadHistory)
        .options(joinedload(DownloadHistory.issue).joinedload(Issue.series))
        .where(post_processing_active_clause())
        .order_by(DownloadHistory.updated_at.desc())
    )
    active_items = list(active_result.unique().scalars().all())
    active_item_ids = {item.id for item in active_items}
    recent_completion_ids = _recent_completion_ids() - active_item_ids
    recent_imported_items: list[DownloadHistory] = []
    if recent_completion_ids:
        recent_result = await session.execute(
            select(DownloadHistory)
            .options(joinedload(DownloadHistory.issue).joinedload(Issue.series))
            .where(DownloadHistory.id.in_(recent_completion_ids), post_processing_imported_clause())
            .order_by(
                DownloadHistory.imported_at.desc().nullslast(),
                DownloadHistory.updated_at.desc(),
            )
        )
        recent_imported_items = list(recent_result.unique().scalars().all())

    live_status_map = await _live_status_map(session, active_items)
    active_items.sort(
        key=lambda item: (
            0 if item.id in live_status_map else 1,
            -(item.updated_at.timestamp() if item.updated_at else 0),
        )
    )

    imported_clause = post_processing_imported_clause()
    if recent_completion_ids:
        imported_clause = and_(imported_clause, DownloadHistory.id.not_in(recent_completion_ids))

    imported_count, failed_count = (
        await session.execute(
            select(
                func.count().filter(imported_clause),
                func.count().filter(post_processing_failed_clause()),
            )
        )
    ).one()
    active_count = len(active_items)
    recent_imported_count = len(recent_imported_items)

    return {
        "active_items": active_items,
        "recent_imported_items": recent_imported_items,
        "queue_captions": await _captions(session, active_items + recent_imported_items),
        "live_status_map": live_status_map,
        "active_count": active_count,
        "recent_imported_count": recent_imported_count,
        "imported_count": imported_count,
        "failed_count": failed_count,
        "total_count": active_count + recent_imported_count + imported_count + failed_count,
    }


async def load_post_processing_live_status_map(
    session: AsyncSession,
    active_items: Sequence[DownloadHistory],
) -> dict[int, dict[str, object]]:
    """Return durable post-processing status without fabricated phase percentages."""
    item_ids = {str(item.id): item.id for item in active_items}
    if not item_ids:
        return {}
    operations = (
        await session.execute(
            select(OperationProgress).where(
                OperationProgress.operation_type == OperationProgressType.POST_PROCESSING,
                OperationProgress.operation_key.in_(item_ids),
            )
        )
    ).scalars()
    now = datetime.now(UTC)
    live_status_map: dict[int, dict[str, object]] = {}
    for operation in operations:
        download_id = item_ids.get(operation.operation_key)
        if download_id is None or operation.state.is_terminal:
            continue
        shows_transfer = operation.phase == "transferring_file"
        started_at = operation.started_at or operation.last_event_at
        live_status_map[download_id] = {
            "phase_label": operation.message,
            "status_label": operation.message,
            "shows_transfer_metrics": shows_transfer,
            "elapsed_seconds": max(0, int((now - started_at).total_seconds())),
            "state_tone": "active",
            "phase_progress_pct": None,
            "phase_progress_label": "In progress",
            "progress_indeterminate": operation.overall_indeterminate,
            "transfer_progress_pct": (operation.overall_percent if shows_transfer else None),
            "transfer_done_bytes": operation.overall_current,
            "transfer_total_bytes": operation.overall_total,
            "transfer_speed_bytes": int(operation.rate) if operation.rate is not None else None,
            "transfer_eta_seconds": operation.eta_seconds,
        }

    return live_status_map


async def load_post_processing_history_context(
    session: AsyncSession,
    *,
    result_value: str,
    client_value: str | None,
    search_query: str,
    page: int,
    sort: str,
    history_id: int | None = None,
) -> dict[str, object]:
    """Load the filtered post-processing history panel context."""
    normalized_result = normalize_post_processing_result_filter(result_value)
    normalized_sort = normalize_post_processing_sort(sort)
    trimmed_search = search_query.strip()
    trimmed_client = client_value.strip() if client_value else ""
    imported_clause = post_processing_imported_clause()
    recent_completion_ids = _recent_completion_ids()
    if recent_completion_ids:
        imported_clause = and_(imported_clause, DownloadHistory.id.not_in(recent_completion_ids))
    failed_clause = post_processing_failed_clause()
    history_filters: list[ColumnElement[bool]] = [or_(imported_clause, failed_clause)]
    if history_id is not None:
        history_filters.append(DownloadHistory.id == history_id)
    if normalized_result == "imported":
        history_filters.append(imported_clause)
    elif normalized_result == "failed":
        history_filters.append(failed_clause)

    if trimmed_client:
        history_filters.append(DownloadHistory.download_client == trimmed_client)

    if trimmed_search:
        history_filters.append(
            history_match(
                trimmed_search,
                Series.title,
                Issue.issue_number,
                Issue.issue_number_text,
                DownloadHistory.title,
            )
        )

    history_imported_count, history_failed_count, busy = (
        await session.execute(
            select(
                func.count().filter(imported_clause),
                func.count().filter(failed_clause),
                select(DownloadHistory.id)
                .where(post_processing_active_clause())
                .correlate(None)
                .exists(),
            )
            .select_from(DownloadHistory)
            .join(Issue, DownloadHistory.issue_id == Issue.id)
            .join(Series, Issue.series_id == Series.id)
            .where(*history_filters)
        )
    ).one()

    history_total = history_imported_count + history_failed_count
    total_pages = max(
        1,
        (history_total + _POST_PROCESSING_HISTORY_PER_PAGE - 1)
        // _POST_PROCESSING_HISTORY_PER_PAGE,
    )
    page = min(page, total_pages)
    offset = (page - 1) * _POST_PROCESSING_HISTORY_PER_PAGE

    history_result = await session.execute(
        select(DownloadHistory, pending_file_review(), history_cleanup_allowed(session))
        .join(Issue, DownloadHistory.issue_id == Issue.id)
        .join(Series, Issue.series_id == Series.id)
        .options(
            joinedload(DownloadHistory.issue).joinedload(Issue.series),
            joinedload(DownloadHistory.issue)
            .joinedload(Issue.library_file)
            .load_only(
                LibraryFile.file_path,
                LibraryFile.issue_id,
                LibraryFile.naming_snapshot,
                LibraryFile.storage_mode,
                LibraryFile.file_format,
            ),
        )
        .where(*history_filters)
        .order_by(*get_post_processing_history_order_by(normalized_sort))
        .limit(_POST_PROCESSING_HISTORY_PER_PAGE)
        .offset(offset)
    )
    history_rows = history_result.unique().all()
    history_items = [item for item, _, _ in history_rows]
    from pullbox.services.download_publication_recovery import pending_download_publications
    from pullbox.services.issue_file_service import resolve_configured_utility_trash_dir
    from pullbox.services.post_processing_metadata_review import has_download_metadata_review
    from pullbox.services.post_processing_size_approval import size_approval_details

    publications = await pending_download_publications(session, history_items)
    current_paths = {}
    changed_copies = set()
    claimed = set()
    retryable = set()
    conversions = set()
    metadata_reviews = set()
    dismissed = set()
    dismissible = set()
    protected = {item.id for item, _, removable in history_rows if not removable}
    pending = {item.id for item, opened, _ in history_rows if opened}
    for item in history_items:
        file = item.issue.library_file
        if item.final_path and file:
            current_paths[item.id] = file.file_path
        if item.state != DownloadState.FAILED:
            continue
        if last_processing_reason(item) == "dismissed":
            dismissed.add(item.id)
            continue
        if (
            item.post_processing_claim_token is not None
            or item.post_processing_claimed_at is not None
        ):
            claimed.add(item.id)
            continue
        if (
            item.id in protected
            and item.id not in publications
            and not item.submission_hold
            and not item.imported_at
            and not (item.download_client == DownloadClientType.DIRECT and item.id in pending)
        ):
            dismissible.add(item.id)
        if item.download_client == DownloadClientType.DIRECT:
            continue
        if registration_changed(item, file):
            changed_copies.add(item.id)
        elif item.id not in publications and retry_candidate(item):
            retryable.add(item.id)
            if not file or not item.final_path:
                continue
            if file.file_format in {FileFormat.CBR, FileFormat.CB7, FileFormat.PDF}:
                conversions.add(item.id)
            elif file.file_format == FileFormat.CBZ and has_download_metadata_review(item):
                metadata_reviews.add(item.id)

    size_approvals = {
        item.id: details
        for item in history_items
        if item.id not in claimed and (details := size_approval_details(item)) is not None
    }
    client_options = await load_post_processing_client_options(
        session,
        current_client=trimmed_client or None,
    )

    return {
        "history_items": history_items,
        "history_captions": await _captions(session, history_items),
        "current_paths": current_paths,
        "changed_copies": changed_copies,
        "claimed_downloads": claimed,
        "retryable_downloads": retryable,
        "conversions": conversions,
        "needs_trash": bool(conversions)
        and await resolve_configured_utility_trash_dir(session) is None,
        "protected_history": protected,
        "dismissible": dismissible,
        "dismissed": dismissed,
        "processing_busy": busy or bool(recent_completion_ids),
        "history_id": history_id,
        "size_approvals": size_approvals,
        "publication_recoveries": publications,
        "direct_metadata_reviews": await pending_direct_metadata_reviews(session, history_items),
        "metadata_reviews": metadata_reviews,
        "history_total": history_total,
        "history_imported_count": int(history_imported_count or 0),
        "history_failed_count": int(history_failed_count or 0),
        "page": page,
        "total_pages": total_pages,
        "result_filter": normalized_result,
        "client_filter": trimmed_client,
        "client_options": client_options,
        "search_query": trimmed_search,
        "sort": normalized_sort,
    }


@router.get("/post-processing", response_class=HTMLResponse, include_in_schema=False)
async def post_processing(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
    tab: str = Query("queue"),
    result: str | None = Query(None),
    filter: str | None = Query(None, alias="filter"),
    client: str | None = Query(None),
    search: str = Query(""),
    sort: str = Query("-completed_at"),
    page: int = Query(1, ge=1),
    history_id: int | None = Query(None, ge=1, lt=2**63),
) -> Response:
    """Render the post-processing page showing file processing status."""
    normalized_tab = normalize_post_processing_tab(tab)
    result_filter = resolve_post_processing_result_filter(result, filter)
    if normalized_tab == "queue":
        panel = await load_post_processing_status_context(session)
    else:
        panel = await load_post_processing_history_context(
            session,
            result_value=result_filter,
            client_value=client,
            search_query=search,
            page=page,
            sort=sort,
            history_id=history_id,
        )

    ctx = _ctx(
        request,
        user,
        tab=normalized_tab,
        download_client_label=_client_label,
        **panel,
    )

    if request.headers.get("HX-Request"):
        if normalized_tab == "history" and request.headers.get("HX-Target") == "pp-history-results":
            return _templates().TemplateResponse(
                request, "partials/pp_history_results_bundle.html", ctx
            )
        return _templates().TemplateResponse(request, "partials/pp_content_bundle.html", ctx)

    return _templates().TemplateResponse(request, "pages/post_processing.html", ctx)


@router.get("/htmx/post-processing/queue", response_class=HTMLResponse, include_in_schema=False)
async def htmx_pp_queue(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Return the post-processing queue partial for HTMX polling."""
    status_ctx = await load_post_processing_status_context(session)
    history_total = typing_cast("int", status_ctx["imported_count"]) + typing_cast(
        "int", status_ctx["failed_count"]
    )
    return _templates().TemplateResponse(
        request,
        "partials/pp_queue_bundle.html",
        _ctx(
            request,
            user,
            tab="queue",
            history_total=history_total,
            download_client_label=_client_label,
            **status_ctx,
        ),
        headers=_sidebar_badge_no_store_headers,
    )


@router.get(
    "/htmx/post-processing/queue/{download_id}/detail",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def htmx_pp_queue_detail(
    request: Request,
    download_id: int,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Return one active post-processing row's deferred detail cards."""
    result = await session.execute(
        select(DownloadHistory)
        .options(joinedload(DownloadHistory.issue).joinedload(Issue.series))
        .where(
            DownloadHistory.id == download_id,
            post_processing_active_clause(),
        )
    )
    dl = result.unique().scalar_one_or_none()
    if dl is None:
        raise HTTPException(status_code=404, detail="Post-processing queue item not found")

    live_status_map = await _live_status_map(session, [dl])
    return _templates().TemplateResponse(
        request,
        "partials/pp_queue_detail.html",
        _ctx(
            request,
            user,
            dl=dl,
            queue_captions=await _captions(session, [dl]),
            live=live_status_map.get(dl.id),
            download_client_label=_client_label,
        ),
    )


@router.get("/htmx/post-processing/status", response_class=HTMLResponse, include_in_schema=False)
async def htmx_pp_status(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Backward-compatible alias for the post-processing queue partial."""
    return await htmx_pp_queue(request, user, session)


@router.get("/htmx/post-processing/history", response_class=HTMLResponse, include_in_schema=False)
async def htmx_pp_history(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
    result: str | None = Query(None),
    filter: str | None = Query(None, alias="filter"),
    client: str | None = Query(None),
    search: str = Query(""),
    sort: str = Query("-completed_at"),
    page: int = Query(1, ge=1),
    history_id: int | None = Query(None, ge=1, lt=2**63),
) -> Response:
    """Return the post-processing history partial for HTMX polling."""
    result_filter = resolve_post_processing_result_filter(result, filter)
    history_ctx = await load_post_processing_history_context(
        session,
        result_value=result_filter,
        client_value=client,
        search_query=search,
        page=page,
        sort=sort,
        history_id=history_id,
    )
    return _templates().TemplateResponse(
        request,
        "partials/pp_history_results_bundle.html",
        _ctx(
            request,
            user,
            tab="history",
            download_client_label=_client_label,
            **history_ctx,
        ),
    )
