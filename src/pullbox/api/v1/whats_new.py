"""What's New API routes."""

from __future__ import annotations

from dataclasses import asdict
from datetime import date
from typing import TYPE_CHECKING, Annotated, Any, Never

from fastapi import (
    APIRouter,
    BackgroundTasks,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from pullbox.api.deps import AuthenticatedUser, DbSession, InteractiveOperatorUser  # noqa: TC001
from pullbox.config import get_settings
from pullbox.core.events import IssueWanted, get_event_bus
from pullbox.core.exceptions import PullboxError, ValidationError
from pullbox.core.metadata_identity_state import IdentityReviewRequiredError
from pullbox.core.metadata_proxy import locg_enabled
from pullbox.providers.metadata.locg import (
    CatalogPendingError,
    CatalogPreviewError,
    LocgDiscovery,
    LocgPausedError,
)
from pullbox.schemas.search import (
    DcGrabRequest,
    DcGrabResponse,
    DirectGrabRequest,
    DirectGrabResponse,
    GrabReleaseRequest,
    GrabReleaseResponse,
)
from pullbox.schemas.whats_new import (
    WhatsNewCacheMetadata,
    WhatsNewCurrentWeekResponse,
    WhatsNewIssueSelection,
    WhatsNewSeriesSelection,
    WhatsNewTrackSelection,
    WhatsNewUpcomingResponse,
    WhatsNewWatchRequest,
)
from pullbox.services.library_root_management import available_add_series_roots
from pullbox.services.locg_series_add import add_locg_series, plan_locg_add
from pullbox.services.metadata_identity_attachment import IdentityAttachmentConflictError
from pullbox.services.metadata_series_adoption import SeriesAdoptionError
from pullbox.services.series_interest import (
    ACTIVE_STATES,
    cancel_watch,
    find_watch,
    resolve_watched_release,
    save_watch,
    unavailable_watch_destination,
    watch_allowed,
    watch_response,
)
from pullbox.services.whats_new_actions import (
    WhatsNewSelectionError,
    load_release_selection,
)
from pullbox.services.whats_new_cache_service import WhatsNewCacheService
from pullbox.services.whats_new_exact_add import add_exact_release
from pullbox.services.whats_new_grab import validate_issue_selection
from pullbox.services.whats_new_locg import review_target
from pullbox.services.whats_new_refresh_queue import (
    RefreshQueueStatus,
    WhatsNewRefreshCoordinator,
    run_whats_new_refresh,
)
from pullbox.services.whats_new_track import track_release_series
from pullbox.services.whats_new_watch_add import PublishedCatalogDeferredError

if TYPE_CHECKING:
    from pullbox.models.whats_new import WhatsNewReleaseCache
    from pullbox.services.whats_new_actions import ReleaseSelection

router = APIRouter(prefix="/whats-new", tags=["whats-new"], include_in_schema=False)
refresh_coordinator = WhatsNewRefreshCoordinator(runner=run_whats_new_refresh)

StoreDateQuery = Annotated[date | None, Query(alias="date")]


class ReleaseLocgAdd(BaseModel):
    model_config = ConfigDict(extra="forbid")
    create_series_json: bool = Field(False, strict=True)
    selection: WhatsNewSeriesSelection
    token: str = Field(pattern=r"^[a-f0-9]{64}$")


def _release_reader(request: Request) -> LocgDiscovery:
    reader = getattr(request.app.state, "locg_discovery", None)
    if (
        not get_settings().metadata_whats_new_actions_enabled
        or not locg_enabled()
        or not isinstance(reader, LocgDiscovery)
    ):
        raise HTTPException(404, "LOCG discovery is not enabled.")
    return reader


@router.post("/locg-preview")
async def review_locg_release(
    request: Request,
    body: WhatsNewSeriesSelection,
    session: DbSession,
    user: InteractiveOperatorUser,
) -> JSONResponse:
    reader = _release_reader(request)
    actor = user.id
    try:
        target = await review_target(session, body)
        await session.rollback()
        await target.preview(reader)
        selection = target.reviewed(reader)
        if await review_target(session, body) != target:
            raise WhatsNewSelectionError("The release changed. Reload What's New.")
        plan = await plan_locg_add(session, selection, actor)
    except CatalogPendingError as pending:
        return JSONResponse({"catalog_progress": pending.progress}, status_code=202)
    except LocgPausedError as exc:
        raise HTTPException(429, str(exc)) from exc
    except (CatalogPreviewError, WhatsNewSelectionError) as exc:
        raise HTTPException(409, str(exc)) from exc
    return JSONResponse(
        {
            "add": asdict(plan),
            "title": selection.title,
            "year": selection.year,
            "publisher": selection.series.publisher,
            "issue_count": len(selection.issues),
            "edition": bool(selection.publication),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/locg-add", status_code=201)
async def confirm_locg_release(
    request: Request,
    body: ReleaseLocgAdd,
    session: DbSession,
    user: InteractiveOperatorUser,
    response: Response,
) -> dict[str, object]:
    reader = _release_reader(request)
    actor = user.id
    try:
        target = await review_target(session, body.selection)
        selection = target.reviewed(reader)
        await session.rollback()

        async def guard() -> None:
            if (
                _release_reader(request) is not reader
                or await review_target(session, body.selection, lock=True) != target
                or target.reviewed(reader).revision != selection.revision
            ):
                raise WhatsNewSelectionError("The catalog changed. Review this release again.")

        added = await add_locg_series(
            session,
            selection,
            actor,
            body.token,
            create_series_json=body.create_series_json,
            cover=reader.cached_cover(selection),
            reader=reader,
            before_adopt=guard,
        )
    except (CatalogPreviewError, WhatsNewSelectionError) as exc:
        raise HTTPException(409, str(exc)) from exc
    if added.sidecar:
        response.headers["X-Pullbox-Series-Json"] = added.sidecar
    return {"id": added.series_id, "title": selection.title}


class ReleaseGrabRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selection: WhatsNewIssueSelection
    result: GrabReleaseRequest | DirectGrabRequest | DcGrabRequest


_grabbing_issues: set[int] = set()


@router.post("/grab", status_code=201)
async def grab_selected_release(
    body: ReleaseGrabRequest, session: DbSession, user: InteractiveOperatorUser
) -> object:
    """Admit one confirmed missing issue, then use the current selected-grab handlers."""
    from pullbox.api.v1 import issues

    if not get_settings().metadata_whats_new_actions_enabled:
        raise HTTPException(404, "Release discovery actions are not enabled.")
    issue_id = body.selection.issue_id
    if issue_id in _grabbing_issues:
        raise HTTPException(409, "This issue already has a Grab request in progress.")
    _grabbing_issues.add(issue_id)
    try:
        try:
            await validate_issue_selection(session, body.selection)
        except WhatsNewSelectionError as exc:
            raise HTTPException(409, str(exc)) from exc
        response: DirectGrabResponse | DcGrabResponse | GrabReleaseResponse
        if isinstance(body.result, DirectGrabRequest):
            response = await issues.grab_direct_release(
                issue_id=issue_id, body=body.result, _user=user, session=session
            )
        elif isinstance(body.result, DcGrabRequest):
            response = await issues.grab_direct_connect_release(
                issue_id=issue_id, body=body.result, user=user, session=session
            )
        else:
            response = await issues.grab_release(
                issue_id=issue_id, body=body.result, _user=user, session=session
            )
        await session.commit()
        return response
    finally:
        _grabbing_issues.discard(issue_id)


@router.post("/issue-state")
async def release_issue_state(
    body: WhatsNewIssueSelection, session: DbSession, user: InteractiveOperatorUser
) -> dict[str, object]:
    del user
    try:
        state = await validate_issue_selection(session, body, require_missing=False)
    except WhatsNewSelectionError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"issue_id": state.issue_id, "state": state.state.value, "label": state.label}


@router.post("/watch")
async def create_release_watch(
    body: WhatsNewWatchRequest, session: DbSession, user: InteractiveOperatorUser
) -> dict[str, object]:
    if not get_settings().metadata_whats_new_actions_enabled:
        raise HTTPException(404, "Release discovery actions are not enabled.")
    try:
        result = watch_response(await save_watch(session, body, user.id))
        await session.commit()
        return result
    except WhatsNewSelectionError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/track")
async def track_local_series(
    body: WhatsNewTrackSelection, session: DbSession, _user: InteractiveOperatorUser
) -> dict[str, object]:
    if not get_settings().metadata_whats_new_actions_enabled:
        raise HTTPException(404, "Release discovery actions are not enabled.")
    try:
        wanted = await track_release_series(session, body)
        await session.commit()
    except WhatsNewSelectionError as exc:
        await session.rollback()
        raise HTTPException(409, str(exc)) from exc
    for issue_id, series_id in wanted:
        await get_event_bus().emit(IssueWanted(issue_id=issue_id, series_id=series_id))
    return {"id": body.expected_series_id, "monitored": True}


@router.post("/add-series")
async def add_published_series(
    body: WhatsNewSeriesSelection, session: DbSession, user: InteractiveOperatorUser
) -> dict[str, object]:
    if not get_settings().metadata_whats_new_actions_enabled:
        raise HTTPException(404, "Release discovery actions are not enabled.")
    try:
        return await add_exact_release(session, body, user.id)
    except (WhatsNewSelectionError, PublishedCatalogDeferredError) as exc:
        raise HTTPException(409, str(exc)) from exc
    except (
        SeriesAdoptionError,
        IdentityAttachmentConflictError,
        IdentityReviewRequiredError,
        ValidationError,
    ) as exc:
        raise HTTPException(
            409, "The exact catalog or library could not be confirmed. Use Find & Add."
        ) from exc


@router.post("/watch/{interest_id}/cancel")
async def cancel_release_watch(
    interest_id: Annotated[int, Path(gt=0, le=2**31 - 1)],
    session: DbSession,
    user: InteractiveOperatorUser,
) -> dict[str, object]:
    if not get_settings().metadata_whats_new_actions_enabled:
        raise HTTPException(404, "Release discovery actions are not enabled.")
    try:
        result = watch_response(await cancel_watch(session, interest_id, user.id))
        await session.commit()
        return result
    except WhatsNewSelectionError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/resolve/{cache_id}/{release_id}")
async def resolve_release_context(
    cache_id: Annotated[int, Path(gt=0, le=2**31 - 1)],
    release_id: Annotated[int, Path(gt=0, le=2**63 - 1)],
    session: DbSession,
    _user: InteractiveOperatorUser,
) -> dict[str, object]:
    """Read saved discovery context without fetching providers or matching by title."""
    if not get_settings().metadata_whats_new_actions_enabled:
        raise HTTPException(404, "Release discovery actions are not enabled.")
    try:
        context = await load_release_selection(session, cache_id, release_id)
    except WhatsNewSelectionError as exc:
        raise HTTPException(409, str(exc)) from exc
    return await _release_context_response(session, context)


@router.get("/watch/{interest_id}/resolve")
async def resolve_watch_context(
    interest_id: Annotated[int, Path(gt=0, le=2**31 - 1)],
    session: DbSession,
    _user: InteractiveOperatorUser,
    expected_root_id: Annotated[int | None, Query(gt=0, le=2**31 - 1)] = None,
) -> dict[str, object]:
    if not get_settings().metadata_whats_new_actions_enabled:
        raise HTTPException(404, "Release discovery actions are not enabled.")
    try:
        context = await resolve_watched_release(session, interest_id)
    except WhatsNewSelectionError as exc:
        raise HTTPException(409, str(exc)) from exc
    return await _release_context_response(
        session, context, interest_id=interest_id, expected_root_id=expected_root_id
    )


async def _release_context_response(
    session: DbSession,
    context: ReleaseSelection,
    *,
    interest_id: int | None = None,
    expected_root_id: int | None = None,
) -> dict[str, object]:
    watch_roots = await available_add_series_roots(session, require_default=False)
    default_id = (
        watch_roots[0]["id"]
        if watch_roots and watch_roots[0]["is_default_managed_destination"]
        else None
    )
    roots = watch_roots if default_id else []
    interest = await find_watch(session, context.locg_series_id) if context.locg_series_id else None
    if interest_id is not None and (
        interest is None or interest.id != interest_id or interest.state not in ACTIVE_STATES
    ):
        raise HTTPException(409, "This Watch is no longer active. Reload the Pull List.")
    destination_problem = None
    if interest is not None and interest.state in ACTIVE_STATES:
        if expected_root_id is not None and interest.target_library_root_id != expected_root_id:
            raise HTTPException(
                409, "The watched destination changed. Close and reopen Find & Add."
            )
        roots = [root for root in watch_roots if root["id"] == interest.target_library_root_id]
        if not roots:
            destination_problem = await unavailable_watch_destination(session, interest)
    return {
        "selection": context.selection.model_dump(),
        "title": context.title,
        "publisher": context.publisher,
        "year": context.year,
        "can_link": context.locg_series_id is not None,
        "locg_series_id": context.locg_series_id,
        "roots": roots,
        "watch_destination_problem": destination_problem,
        "active_watch_id": interest.id if interest and interest.state in ACTIVE_STATES else None,
        "watch_roots": watch_roots,
        "watch_default_id": default_id,
        "can_watch": await watch_allowed(session, context),
    }


@router.get("")
async def get_whats_new(
    session: DbSession,
    _user: AuthenticatedUser,
    store_date: StoreDateQuery = None,
    publisher: str | None = None,
    upcoming: bool = False,
) -> WhatsNewCurrentWeekResponse | WhatsNewUpcomingResponse:
    """Return cached release data for the What's New page."""
    service = WhatsNewCacheService()
    if upcoming:
        row = await service.get_upcoming(session, publisher=publisher)
        payload = row.payload if row is not None else None
        if row is None and publisher:
            row = await service.get_upcoming(session)
            payload = (
                _filter_upcoming_payload_by_publisher(row.payload, publisher)
                if row is not None
                else None
            )
        if row is None:
            _raise_empty_cache()
        assert row is not None
        assert payload is not None
        return WhatsNewUpcomingResponse(
            **payload,
            cache=_cache_metadata(service, row),
        )

    if store_date is None:
        row = await service.get_latest_current_week(session)
    else:
        row = await service.get_current_week(session, store_date)
    if row is None:
        _raise_empty_cache()
    assert row is not None
    return WhatsNewCurrentWeekResponse(
        **row.payload,
        cache=_cache_metadata(service, row),
    )


@router.post("/refresh", status_code=status.HTTP_202_ACCEPTED)
async def refresh_whats_new(
    background_tasks: BackgroundTasks,
    _user: AuthenticatedUser,
) -> dict[str, object]:
    """Queue a refresh of cached release data."""
    result = await refresh_coordinator.queue_refresh(background_tasks)
    if result.status == RefreshQueueStatus.ALREADY_RUNNING:
        raise PullboxError(
            result.message,
            code="WHATS_NEW_REFRESH_IN_PROGRESS",
            status_code=409,
        )
    return {"status": result.status.value, "message": result.message}


def _cache_metadata(
    service: WhatsNewCacheService,
    row: WhatsNewReleaseCache,
) -> WhatsNewCacheMetadata:
    stale = service.is_stale(row)
    return WhatsNewCacheMetadata(
        status=service.cache_status_label(row),
        fetched_at=row.fetched_at,
        last_successful_refresh_at=row.last_successful_refresh_at,
        stale=stale,
    )


def _filter_upcoming_payload_by_publisher(
    payload: dict[str, Any],
    publisher: str,
) -> dict[str, Any]:
    filtered = dict(payload)
    weeks = payload.get("weeks")
    if not isinstance(weeks, list):
        filtered["weeks"] = []
        return filtered

    filtered_weeks: list[dict[str, Any]] = []
    for value in weeks:
        if not isinstance(value, dict):
            continue
        issues = value.get("issues")
        if not isinstance(issues, list):
            continue
        filtered_issues = [
            issue
            for issue in issues
            if isinstance(issue, dict) and _issue_publisher_matches(issue, publisher)
        ]
        if not filtered_issues:
            continue
        week = dict(value)
        week["issues"] = filtered_issues
        week["count"] = len(filtered_issues)
        filtered_weeks.append(week)

    filtered["weeks"] = filtered_weeks
    return filtered


def _issue_publisher_matches(issue: dict[str, Any], publisher: str) -> bool:
    value = issue.get("publisher")
    if not isinstance(value, dict):
        return False
    return _normalize_publisher_name(value.get("name")) == _normalize_publisher_name(publisher)


def _normalize_publisher_name(value: object) -> str:
    return str(value or "").strip().casefold()


def _raise_empty_cache() -> Never:
    raise PullboxError(
        "No cached release data is available yet.",
        code="WHATS_NEW_CACHE_EMPTY",
        status_code=503,
    )
