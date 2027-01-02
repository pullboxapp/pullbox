"""What's New UI route."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, date
from math import ceil
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Path, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from starlette.responses import Response  # noqa: TC002

from pullbox.api.deps import AuthenticatedUser, DbSession, InteractiveOperatorUser  # noqa: TC001
from pullbox.config import get_settings
from pullbox.core.metadata_identity import MetadataSource
from pullbox.services import whats_new_listing as listing
from pullbox.services.series_interest import active_watches
from pullbox.services.whats_new_actions import (
    WhatsNewSelectionError,
    can_offer_watch,
    load_release_selection,
    local_release_series,
    release_series_id,
    selectable_release_id,
    series_published_as_of,
)
from pullbox.services.whats_new_cache_service import WhatsNewCacheService
from pullbox.services.whats_new_editions import series_release
from pullbox.services.whats_new_exact_add import current_release_evidence, release_offers
from pullbox.services.whats_new_grab import cache_fingerprint, has_grab_capability
from pullbox.services.whats_new_issue_state import (
    ReleaseIssueStatus,
    local_release_issues,
)
from pullbox.services.whats_new_library_matches import native_library_matches
from pullbox.services.whats_new_locg import locg_candidates
from pullbox.ui.series_routes import _request_search_cache, load_add_series_search_context

if TYPE_CHECKING:
    from pullbox.models.whats_new import WhatsNewReleaseCache

router = APIRouter()

_GetTemplates = Callable[[], Jinja2Templates]
_BuildContext = Callable[..., dict[str, object]]

_get_templates: _GetTemplates | None = None
_build_context: _BuildContext | None = None

StoreDateQuery = Annotated[date | None, Query(alias="date")]
SearchQuery = Annotated[str, Query(alias="q")]
PublisherQuery = Annotated[str, Query(alias="publisher")]
SortQuery = Annotated[str, Query(alias="sort")]
WindowQuery = Annotated[str, Query(alias="window")]
ReleaseWeekQuery = Annotated[str, Query(alias="release_week")]
PageQuery = Annotated[int, Query(ge=1)]
PerPageQuery = Annotated[int, Query(ge=1, le=100)]


@router.get("/whats-new/find-series/{cache_id}/{release_id}", include_in_schema=False)
async def find_release_series(
    request: Request,
    cache_id: Annotated[int, Path(gt=0, le=2**31 - 1)],
    release_id: Annotated[int, Path(gt=0, le=2**63 - 1)],
    user: InteractiveOperatorUser,
    session: DbSession,
    q: Annotated[str, Query(max_length=512)] = "",
    source: Annotated[MetadataSource | Literal["all"], Query()] = "all",
    page: PageQuery = 1,
) -> dict[str, object]:
    """Explicitly search through Add Series' cache, priority, sorting and owner checks."""
    if not get_settings().metadata_whats_new_actions_enabled:
        raise HTTPException(404, "Release discovery actions are not enabled.")
    try:
        await load_release_selection(session, cache_id, release_id)
    except WhatsNewSelectionError as exc:
        raise HTTPException(409, str(exc)) from exc
    return await load_add_series_search_context(
        session,
        q,
        "relevance",
        page,
        source=source if isinstance(source, MetadataSource) else None,
        cache=_request_search_cache(request),
    )


# Keep the browser helpers available to existing callers.
_payload_view = listing.payload_view
_filter_releases = listing.filter_releases
_sort_releases = listing.sort_releases
_parse_date = listing.parse_date
_parse_float = listing.parse_float
_parse_int = listing.parse_int
_release_list_view = listing.release_list_view
_release_publisher_label = listing.release_publisher_label
_release_view = listing.release_view
_week_view = listing.week_view
_upcoming_release_list_view = listing.upcoming_release_list_view
_series_action_source = listing.series_action_source
_VALID_SORTS = listing.RELEASE_SORTS
_DEFAULT_SORT = "release"
_VALID_WINDOWS = {"current", "upcoming"}


def configure_whats_new_routes(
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
        msg = "What's New routes have not been configured with templates"
        raise RuntimeError(msg)
    return _get_templates()


def _ctx(request: Request, user: object | None = None, **kwargs: object) -> dict[str, object]:
    if _build_context is None:
        msg = "What's New routes have not been configured with a context builder"
        raise RuntimeError(msg)
    context: Mapping[str, object] = _build_context(request, user, **kwargs)
    return dict(context)


@router.get("/whats-new", response_class=HTMLResponse, include_in_schema=False)
async def whats_new_page(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
    store_date: StoreDateQuery = None,
    q: SearchQuery = "",
    publisher: PublisherQuery = "",
    sort: SortQuery = _DEFAULT_SORT,
    window: WindowQuery = "current",
    release_week: ReleaseWeekQuery = "",
    page: PageQuery = 1,
    per_page: PerPageQuery = 25,
) -> Response:
    """Render the read-only What's New page with cached release context."""
    service = WhatsNewCacheService()
    current_week = (
        await service.get_current_week(session, store_date)
        if store_date is not None
        else await service.get_latest_current_week(session)
    )
    upcoming = await service.get_upcoming(session)
    current_week_model = _view_model(service, current_week)
    upcoming_model = _view_model(service, upcoming)
    active_window = _active_window(window, current_week_model, upcoming_model)
    safe_sort = sort if sort in _VALID_SORTS else _DEFAULT_SORT
    upcoming_week_options = _upcoming_week_options(request, upcoming_model)
    selected_upcoming_week = _selected_upcoming_week(release_week, upcoming_week_options)
    upcoming_week_nav = _upcoming_week_nav(upcoming_week_options, selected_upcoming_week)
    upcoming_model = _with_selected_upcoming_week(upcoming_model, selected_upcoming_week)
    scoped_publisher_model = current_week_model if active_window == "current" else upcoming_model
    publisher_options = _publisher_options(scoped_publisher_model, q=q)
    safe_publisher = (
        publisher if any(option_value == publisher for option_value, _ in publisher_options) else ""
    )
    current_week_model = _filtered_view_model(
        current_week_model,
        q=q,
        publisher=safe_publisher,
        sort=safe_sort,
        page=page if active_window == "current" else 1,
        per_page=per_page,
    )
    upcoming_model = _filtered_view_model(
        upcoming_model,
        q=q,
        publisher=safe_publisher,
        sort=safe_sort,
        page=page if active_window == "upcoming" else 1,
        per_page=per_page,
    )
    active_model = current_week_model if active_window == "current" else upcoming_model
    actions_enabled = get_settings().metadata_whats_new_actions_enabled
    if actions_enabled:
        feeds = [row for row in (current_week, upcoming) if row is not None]
        if store_date is not None and current_week != await service.get_latest_current_week(
            session
        ):
            feeds = []
        await _decorate_release_actions(session, [current_week_model, upcoming_model], feeds)
    ctx = _ctx(
        request,
        user,
        active_window=active_window,
        current_week=current_week_model,
        upcoming=upcoming_model,
        publisher_filter=safe_publisher,
        publisher_options=publisher_options,
        q=q,
        sort=safe_sort,
        page=_payload_int(active_model, "page", page),
        per_page=per_page,
        total=_payload_int(active_model, "total", 0),
        total_pages=_payload_int(active_model, "total_pages", 1),
        pagination_base_url=_pagination_base_url(request, publisher=safe_publisher),
        sort_base_url=_sort_base_url(request, publisher=safe_publisher),
        upcoming_week_options=upcoming_week_options,
        selected_upcoming_week=selected_upcoming_week,
        upcoming_week_nav=upcoming_week_nav,
        whats_new_actions_enabled=actions_enabled,
    )
    if (
        request.headers.get("HX-Request") == "true"
        and request.headers.get("HX-History-Restore-Request") != "true"
    ):
        return _templates().TemplateResponse(
            request,
            "partials/whats_new_results_bundle.html",
            ctx,
        )
    return _templates().TemplateResponse(request, "pages/whats_new.html", ctx)


def _view_model(
    service: WhatsNewCacheService,
    row: WhatsNewReleaseCache | None,
) -> dict[str, object] | None:
    if row is None:
        return None
    return {
        "cache_id": row.id,
        "publication_day": row.fetched_at.astimezone(UTC).date(),
        "discovery_fingerprint": cache_fingerprint(row.payload),
        "payload": _payload_view(row.payload),
        "store_date": row.store_date,
        "publisher": row.publisher,
        "cache": {
            "status": service.cache_status_label(row),
            "stale": service.is_stale(row),
            "fetched_at": row.fetched_at,
            "last_successful_refresh_at": row.last_successful_refresh_at,
        },
    }


async def _decorate_release_actions(
    session: DbSession, models: list[dict[str, object] | None], feeds: list[WhatsNewReleaseCache]
) -> None:
    """One bounded ownership lookup for the visible release rows; no provider I/O."""
    releases: list[dict[str, Any]] = []
    for model in models:
        if model is None or not isinstance(model.get("payload"), dict):
            continue
        payload = model["payload"]
        assert isinstance(payload, dict)
        observed = model["publication_day"]
        assert isinstance(observed, date)
        for release in payload.get("issues", []):
            release["discovery_cache_id"] = model["cache_id"]
            release["discovery_fingerprint"] = model["discovery_fingerprint"]
            release["series_published"] = False
            try:
                source = _series_action_source(release)
                release["series_release"] = series_release(source)
                release["discovery_release_id"] = selectable_release_id(source)
                release["discovery_series_id"] = release_series_id(source)
                release["series_published"] = series_published_as_of(source.get("series"), observed)
            except WhatsNewSelectionError:
                release["discovery_release_id"] = None
                release["discovery_series_id"] = None
            releases.append(release)
    owners = await local_release_series(
        session, (r["discovery_series_id"] for r in releases if r["discovery_series_id"])
    )
    issue_states = await local_release_issues(session, releases, owners)
    can_grab = (
        await has_grab_capability(session)
        if any(state and state.state is ReleaseIssueStatus.MISSING for state in issue_states)
        else False
    )
    watches = {
        watch.source_series_id: watch
        for watch in await active_watches(
            session, (r["discovery_series_id"] for r in releases if r["discovery_series_id"])
        )
    }
    today = date.today()
    unresolved = {
        r["discovery_series_id"]
        for r in releases
        if r["discovery_release_id"]
        and r["discovery_series_id"]
        and r["discovery_series_id"] not in owners
    }
    evidence = await current_release_evidence(feeds)
    catalogs = await locg_candidates(session, releases, evidence)
    native = await native_library_matches(session, evidence, unresolved)
    offers = await release_offers(session, evidence, unresolved - native.keys() - watches.keys())
    for release, issue_state in zip(releases, issue_states, strict=True):
        release["local_issue"] = issue_state
        if release["discovery_series_id"] and (
            catalog := catalogs.get(str(release.get("locg_issue_id")))
        ):
            release["locg_offer"] = {
                "cache_id": release["discovery_cache_id"],
                "release_id": catalog.issue,
                "fingerprint": release["discovery_fingerprint"],
            }
        if (
            release["discovery_release_id"]
            and can_grab
            and issue_state
            and issue_state.state is ReleaseIssueStatus.MISSING
            and selectable_release_id(release)
        ):
            release["grab_selection"] = {
                "cache_id": release["discovery_cache_id"],
                "release_id": int(release["locg_issue_id"]),
                "fingerprint": release["discovery_fingerprint"],
                "issue_id": issue_state.issue_id,
            }
        series = owners.get(release["discovery_series_id"])
        if series is not None:
            release["local_series"] = {"id": series.id, "monitored": series.monitored}
        elif issue_state and issue_state.inferred_series:
            release["local_series"] = issue_state.inferred_series
        elif release["discovery_release_id"] and (
            badge := native.get(release["discovery_series_id"])
        ):
            release["local_series"] = badge
            release["native_series_match"] = True
        watch = watches.get(release["discovery_series_id"])
        if (
            (offer := offers.get(release["discovery_series_id"]))
            and release["discovery_release_id"]
            and release["series_published"]
            and release.get("series_release")
        ):
            release_id = int(release["discovery_release_id"])
            release["exact_offer"] = {
                "cache_id": release["discovery_cache_id"],
                "release_id": release_id,
                "fingerprint": offer.fingerprint(release["discovery_fingerprint"], release_id),
            }
        if watch is not None:
            release["watch_id"] = watch.id
            release["watch_state"] = watch.state.value
        release["watchable"] = bool(
            release.get("series_release")
            and not release.get("local_series")
            and release["discovery_series_id"] not in native
            and (len(feeds) == 1 or release["discovery_series_id"] in evidence.claims)
            and release["discovery_series_id"] not in evidence.observed_published
            and can_offer_watch(
                release["discovery_series_id"],
                release.get("store_date"),
                today=today,
                series_published=release["series_published"],
            )
        )


def _active_window(
    requested_window: str,
    current_week: dict[str, object] | None,
    upcoming: dict[str, object] | None,
) -> str:
    if requested_window == "upcoming" and upcoming is not None:
        return requested_window
    if requested_window == "current" and current_week is not None:
        return requested_window
    if current_week is None and upcoming is not None:
        return "upcoming"
    return "current"


def _filtered_view_model(
    model: dict[str, object] | None,
    *,
    q: str,
    publisher: str,
    sort: str,
    page: int,
    per_page: int,
) -> dict[str, object] | None:
    if model is None:
        return None
    raw_payload = model.get("payload")
    payload: dict[str, Any] = dict(raw_payload) if isinstance(raw_payload, dict) else {}
    issues = [issue for issue in payload.get("issues", []) if isinstance(issue, dict)]
    filtered = _filter_releases(issues, q=q, publisher=publisher)
    filtered = _sort_releases(filtered, sort)
    total = len(filtered)
    total_pages = max(1, ceil(total / per_page)) if per_page > 0 else 1
    safe_page = min(max(page, 1), total_pages)
    start = (safe_page - 1) * per_page
    payload["issues"] = filtered[start : start + per_page]
    payload["count"] = total
    payload["total"] = total
    payload["unfiltered_count"] = len(issues)
    payload["page"] = safe_page
    payload["per_page"] = per_page
    payload["total_pages"] = total_pages
    return {**model, "payload": payload}


def _publisher_options(
    model: dict[str, object] | None,
    *,
    q: str,
) -> list[tuple[str, str]]:
    names: set[str] = set()
    payload = model.get("payload") if model else None
    if not isinstance(payload, dict):
        return [("", "All Publishers")]
    issues = [issue for issue in payload.get("issues", []) if isinstance(issue, dict)]
    for release in _filter_releases(issues, q=q, publisher=""):
        name = _release_publisher_label(release)
        if name:
            names.add(name)
    return [("", "All Publishers"), *[(name, name) for name in sorted(names, key=str.casefold)]]


def _upcoming_week_options(
    request: Request,
    upcoming: dict[str, object] | None,
) -> list[dict[str, object]]:
    if upcoming is None:
        return []
    payload = upcoming.get("payload")
    if not isinstance(payload, dict):
        return []
    weeks = payload.get("weeks")
    if not isinstance(weeks, list):
        return []
    options: list[dict[str, object]] = []
    seen: set[str] = set()
    for week in weeks:
        if not isinstance(week, dict):
            continue
        store_date = _parse_date(week.get("store_date"))
        if not isinstance(store_date, date):
            continue
        value = store_date.isoformat()
        if value in seen:
            continue
        seen.add(value)
        count = _parse_int(week.get("count")) or 0
        options.append(
            {
                "value": value,
                "label": f"{store_date.strftime('%b %d, %Y')} ({count})",
                "count": count,
                "url": _replace_query_url(
                    request,
                    {"window": "upcoming", "release_week": value},
                    drop={"page", "publisher"},
                ),
            }
        )
    return sorted(options, key=lambda option: str(option["value"]))


def _selected_upcoming_week(
    requested_week: str,
    options: list[dict[str, object]],
) -> str:
    values = [str(option["value"]) for option in options]
    requested = requested_week.strip()
    if requested in values:
        return requested
    return values[0] if values else ""


def _upcoming_week_nav(
    options: list[dict[str, object]],
    selected_week: str,
) -> dict[str, object]:
    values = [str(option["value"]) for option in options]
    selected_index = values.index(selected_week) if selected_week in values else -1
    selected = options[selected_index] if selected_index >= 0 else None
    previous_option = options[selected_index - 1] if selected_index > 0 else None
    next_option = options[selected_index + 1] if 0 <= selected_index < len(options) - 1 else None
    return {
        "selected": selected,
        "previous": previous_option,
        "next": next_option,
        "position": selected_index + 1 if selected_index >= 0 else 0,
        "total": len(options),
    }


def _with_selected_upcoming_week(
    upcoming: dict[str, object] | None,
    selected_week: str,
) -> dict[str, object] | None:
    if upcoming is None or not selected_week:
        return upcoming
    raw_payload = upcoming.get("payload")
    if not isinstance(raw_payload, dict):
        return upcoming
    payload = dict(raw_payload)
    weeks = payload.get("weeks")
    if not isinstance(weeks, list):
        return upcoming
    selected = next(
        (
            week
            for week in weeks
            if isinstance(week, dict) and _week_option_value(week) == selected_week
        ),
        None,
    )
    if selected is None:
        return upcoming
    issues = _upcoming_release_list_view([selected])
    payload["issues"] = issues
    payload["count"] = len(issues)
    payload["selected_week"] = selected_week
    payload["selected_week_date"] = _parse_date(selected.get("store_date"))
    payload["variant_rows_hidden"] = _parse_int(selected.get("variant_rows_hidden")) or 0
    return {**upcoming, "payload": payload}


def _week_option_value(week: dict[str, object]) -> str:
    store_date = _parse_date(week.get("store_date"))
    return store_date.isoformat() if isinstance(store_date, date) else ""


def _payload_int(model: dict[str, object] | None, key: str, fallback: int) -> int:
    if model is None:
        return fallback
    payload = model.get("payload")
    if not isinstance(payload, dict):
        return fallback
    parsed = _parse_int(payload.get(key))
    return parsed if parsed is not None else fallback


def _pagination_base_url(request: Request, *, publisher: str) -> str:
    params = [
        (key, value)
        for key, value in request.query_params.multi_items()
        if key not in {"page", "publisher"} and value != ""
    ]
    if publisher:
        params.append(("publisher", publisher))
    query = urlencode(params)
    return f"{request.url.path}?{query}" if query else request.url.path


def _sort_base_url(request: Request, *, publisher: str) -> str:
    params = [
        (key, value)
        for key, value in request.query_params.multi_items()
        if key not in {"page", "publisher", "sort"} and value != ""
    ]
    if publisher:
        params.append(("publisher", publisher))
    query = urlencode(params)
    return f"{request.url.path}?{query}" if query else request.url.path


def _replace_query_url(
    request: Request,
    replacements: dict[str, str],
    *,
    drop: set[str],
) -> str:
    params = [
        (key, value)
        for key, value in request.query_params.multi_items()
        if key not in drop and key not in replacements and value != ""
    ]
    params.extend((key, value) for key, value in replacements.items() if value)
    query = urlencode(params)
    return f"{request.url.path}?{query}" if query else request.url.path
