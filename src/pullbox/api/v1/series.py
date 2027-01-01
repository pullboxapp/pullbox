"""Series API routes — CRUD, monitoring, search, and metadata refresh."""

import asyncio
import json
import time
from typing import Annotated, Any, Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ColumnElement, func, inspect, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import contains_eager

from pullbox.api.deps import (
    AuthenticatedUser,
    DbSession,
    DeletionToken,
    InteractiveOperatorUser,
    require_interactive_auth,
)
from pullbox.config import get_settings
from pullbox.core.events import IssueWanted, get_event_bus
from pullbox.core.exceptions import NotFoundError, ValidationError
from pullbox.core.library_policy import load_search_on_add_default
from pullbox.core.metadata_identity import MetadataSource
from pullbox.core.metadata_identity_state import IdentityReviewRequiredError
from pullbox.core.operation_logging import committed_event
from pullbox.models.issue import Issue
from pullbox.models.search_log import SearchLog, SearchType
from pullbox.models.series import IssueCatalogState, Series, SeriesStatus
from pullbox.providers.metadata.locg import CatalogPendingError
from pullbox.schemas.issue import IssueListResponse
from pullbox.schemas.metadata_sources import SourceOutcome, SourceStatus
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.schemas.series import (
    SeriesBulkDelete,
    SeriesBulkUpdate,
    SeriesCreate,
    SeriesDeleteContextRequest,
    SeriesDeleteContextResponse,
    SeriesListResponse,
    SeriesMonitorPreview,
    SeriesMonitorSelection,
    SeriesRefreshResponse,
    SeriesResponse,
    SeriesUpdate,
    SourceSeriesCreate,
)
from pullbox.services import series_completion
from pullbox.services.cover_url_service import build_series_cover_url
from pullbox.services.deletion_preview import DeletePreview, DeleteScope
from pullbox.services.detail_acquisition import detail_facts
from pullbox.services.history_identity import search_identity
from pullbox.services.issue_file_service import resolve_configured_utility_trash_dir
from pullbox.services.metadata_catalog_review import approve_catalog_review
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_identity_attachment import IdentityAttachmentConflictError
from pullbox.services.metadata_read_cache import source_read_cache
from pullbox.services.metadata_series_add import source_series_add_transaction
from pullbox.services.metadata_series_adoption import (
    SeriesAdoptionError,
    fetch_source_series_bundle,
)
from pullbox.services.metadata_service import MetadataService
from pullbox.services.metadata_source_notices import source_access_detail
from pullbox.services.metadata_sources import load_source_runtime
from pullbox.services.publication_classification import classification
from pullbox.services.search_targets import load_series_wanted_search_targets
from pullbox.services.series_metadata_links import SOURCE_LABELS
from pullbox.services.series_monitoring import (
    BATCH_SIZE,
    MonitoringChangedError,
    monitoring_plan,
    transition_issues,
)
from pullbox.services.series_service import SeriesService
from pullbox.services.series_sidecar import (
    create_added_series_sidecar,
    sync_refreshed_series_sidecars,
)
from pullbox.services.whats_new_actions import (
    WhatsNewSelectionError,
    link_confirmed_release,
    validate_release_selection,
)
from pullbox.tasks.search_task import search_series_issues

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/series", tags=["series"])

# Strong references to background tasks to prevent garbage collection
_background_tasks: set[asyncio.Task[object]] = set()
_MONITOR_CHANGED = "The preview expired or the selection changed. Review the changes again."


# ── Helpers ───────────────────────────────────────────────────────────


def _issue_status_counts_subquery(scope: ColumnElement[bool]) -> Any:
    """Use the listing's registered files and in-flight transfers, not saved status alone."""
    facts = detail_facts(scope).c
    return (
        select(
            facts.series_id,
            func.count().filter(facts.owned).label("owned_count"),
            func.count().filter(facts.wanted).label("wanted_count"),
        )
        .group_by(facts.series_id)
        .subquery()
    )


def _enrich_series(
    series: Series,
    *,
    owned_count: int,
    wanted_count: int,
) -> dict[str, object]:
    """Add computed fields (publisher_name, owned_count, wanted_count) to a series."""
    mapper = inspect(type(series))
    data: dict[str, object] = {c.key: getattr(series, c.key) for c in mapper.columns}
    data["cover_path"] = build_series_cover_url(series)
    data["publisher_name"] = series.publisher.name if series.publisher else None
    data["owned_count"] = owned_count
    data["wanted_count"] = wanted_count
    return data


def _enrich_series_list(
    series: Series,
    *,
    owned_count: int,
    wanted_count: int,
) -> dict[str, object]:
    """Add computed fields for list view."""
    return {
        "id": series.id,
        "title": series.title,
        "sort_title": series.sort_title,
        "year_start": series.year_start,
        "status": series.status,
        "series_type": series.series_type,
        "parent_series_id": series.parent_series_id,
        "monitored": series.monitored,
        "issue_count": series.issue_count,
        "issue_catalog_state": series.issue_catalog_state,
        "issue_catalog_last_synced_at": series.issue_catalog_last_synced_at,
        "issue_catalog_last_checked_at": series.issue_catalog_last_checked_at,
        "issue_catalog_error": series.issue_catalog_error,
        "publisher_name": series.publisher.name if series.publisher else None,
        "path": series.path,
        "library_root_id": series.library_root_id,
        "preferred_library_root_id": series.preferred_library_root_id,
        "owned_count": owned_count,
        "wanted_count": wanted_count,
        "cover_path": build_series_cover_url(series),
    }


async def _load_series_response(session: DbSession, series_id: int) -> SeriesResponse:
    """Load a series with relationships and return a validated response."""
    issue_counts = _issue_status_counts_subquery(Issue.series_id == series_id)
    result = await session.execute(
        select(
            Series,
            func.coalesce(issue_counts.c.owned_count, 0).label("owned_count"),
            func.coalesce(issue_counts.c.wanted_count, 0).label("wanted_count"),
        )
        .outerjoin(Series.publisher)
        .outerjoin(issue_counts, issue_counts.c.series_id == Series.id)
        .options(contains_eager(Series.publisher))
        .where(Series.id == series_id)
    )
    row = result.unique().one_or_none()
    if row is None:
        raise NotFoundError("Series", series_id)
    series, owned_count, wanted_count = row
    data = _enrich_series(
        series, owned_count=int(owned_count or 0), wanted_count=int(wanted_count or 0)
    )
    data["classification"] = await classification(session, series)
    return SeriesResponse.model_validate(data)


async def _build_metadata_service(session: DbSession) -> MetadataService:
    """Construct a MetadataService using the DB-stored (encrypted) API key."""
    from pullbox.composition.services import build_metadata_service

    return await build_metadata_service(session)


async def _build_series_service(session: DbSession) -> SeriesService:
    """Construct a SeriesService while preserving the metadata-service patch seam."""
    from pullbox.composition.services import build_series_service

    metadata_svc = await _build_metadata_service(session)
    return build_series_service(metadata_svc)


# ── List ──────────────────────────────────────────────────────────────


@router.get("", response_model=PaginatedResponse[SeriesListResponse])
async def list_series(
    _user: AuthenticatedUser,
    session: DbSession,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    publisher_id: int | None = Query(None, description="Filter by publisher"),
    status: SeriesStatus | None = Query(None, description="Filter by series status"),  # noqa: B008
    monitored: bool | None = Query(None, description="Filter by monitored flag"),
    year: int | None = Query(None, description="Filter by start year"),
    sort: Literal["title", "year", "date_added"] = Query("title", description="Sort field"),
    order: Literal["asc", "desc"] = Query("asc", description="Sort order"),
) -> PaginatedResponse[SeriesListResponse]:
    """List all series with pagination, filtering, and sorting."""
    # Build filter conditions once
    filters = []
    if publisher_id is not None:
        filters.append(Series.publisher_id == publisher_id)
    if status is not None:
        filters.append(Series.status == status)
    if monitored is not None:
        filters.append(Series.monitored == monitored)
    if year is not None:
        filters.append(Series.year_start == year)

    total = (await session.execute(select(func.count(Series.id)).where(*filters))).scalar_one()

    # Apply sorting
    sort_column = {
        "title": Series.sort_title,
        "year": Series.year_start,
        "date_added": Series.created_at,
    }[sort]
    order_clause = sort_column.desc() if order == "desc" else sort_column.asc()

    visible_ids = (
        select(Series.id)
        .where(*filters)
        .order_by(order_clause, Series.id)
        .limit(limit)
        .offset(offset)
    )
    issue_counts = _issue_status_counts_subquery(Issue.series_id.in_(visible_ids))

    query = (
        select(
            Series,
            func.coalesce(issue_counts.c.owned_count, 0).label("owned_count"),
            func.coalesce(issue_counts.c.wanted_count, 0).label("wanted_count"),
        )
        .outerjoin(Series.publisher)
        .outerjoin(issue_counts, issue_counts.c.series_id == Series.id)
        .options(contains_eager(Series.publisher))
        .where(Series.id.in_(visible_ids))
        .order_by(order_clause, Series.id)
    )
    result = await session.execute(query)
    rows = result.unique().all()

    items = [
        SeriesListResponse.model_validate(
            _enrich_series_list(
                series,
                owned_count=int(owned_count or 0),
                wanted_count=int(wanted_count or 0),
            )
        )
        for series, owned_count, wanted_count in rows
    ]
    return PaginatedResponse[SeriesListResponse](
        items=items,
        total=total,
        limit=limit,
        offset=offset,
        has_more=(offset + limit) < total,
    )


# ── Bulk operations (before /{series_id} to avoid path param conflict) ──


@router.post("/monitor-preview")
async def preview_monitoring(
    body: SeriesMonitorSelection, user: AuthenticatedUser, session: DbSession
) -> SeriesMonitorPreview:
    """Review the selection without changing monitoring, scheduling searches or writing files."""
    try:
        return (await monitoring_plan(session, body, user.id)).preview
    except MonitoringChangedError as exc:
        raise HTTPException(409, "A selected series is missing. Refresh and select again.") from exc


def _interactive_monitoring(request: Request) -> bool:
    # Preserve direct API-key commands. A submitted preview is always checked.
    return getattr(request.state, "auth_method", None) != "api_key"


@router.patch("/bulk", status_code=200)
async def bulk_update_series(
    body: SeriesBulkUpdate,
    _user: AuthenticatedUser,
    session: DbSession,
    interactive: Annotated[bool, Depends(_interactive_monitoring)] = False,
) -> dict[str, int]:
    """Bulk-update monitoring and reconcile the related issue states."""
    plan = None
    if body.preview_token:
        try:
            plan = await monitoring_plan(session, body, _user.id, confirm=body.preview_token)
        except MonitoringChangedError as exc:
            raise HTTPException(409, _MONITOR_CHANGED) from exc
    elif interactive:
        raise HTTPException(409, "Review the monitoring changes before applying them.")
    series_ids = sorted(set(body.series_ids))
    updated_ids: set[int] = set()
    changes: list[tuple[int, int]] = []
    for offset in range(0, len(series_ids), BATCH_SIZE):
        chunk = series_ids[offset : offset + BATCH_SIZE]
        statement = update(Series).where(Series.id.in_(chunk))
        if plan is not None:
            statement = statement.where(Series.monitored != body.monitored)
        changed = await session.scalars(
            statement.values(monitored=body.monitored).returning(Series.id)
        )
        updated_ids.update(changed)
        changes.extend(await transition_issues(session, chunk, enabled=body.monitored))

    updated = len(updated_ids)
    skipped = len(series_ids) - updated
    if plan and (updated_ids != plan.series_changes or set(changes) != plan.transitions):
        raise HTTPException(409, _MONITOR_CHANGED)
    if body.monitored:
        event_bus = get_event_bus()
        for issue_id, series_id in changes:
            await event_bus.emit(IssueWanted(issue_id=issue_id, series_id=series_id))
    committed_event(
        session,
        logger,
        "bulk_update_series",
        updated=updated,
        skipped=skipped,
        issues_updated=len(changes),
        previewed=plan is not None,
        monitored=body.monitored,
    )
    if interactive:
        # The listing fetches the new rows immediately on success, before request teardown.
        await session.commit()
    return {"updated": updated, "skipped": skipped}


@router.delete("/bulk", status_code=200)
async def bulk_delete_series(
    body: SeriesBulkDelete,
    _user: AuthenticatedUser,
    session: DbSession,
    preview_token: DeletionToken,
) -> dict[str, int]:
    """Bulk-delete multiple series."""
    from pullbox.services.story_arc_series_detachment import check_series_arc_work

    staged = None
    trash_dir = None
    if body.delete_files or body.delete_folder:
        trash_dir = await resolve_configured_utility_trash_dir(
            session, expected_trash_enabled=body.expected_trash_enabled
        )
    scope = DeleteScope.series(body.series_ids)
    review = await scope.confirm(
        session,
        _user.id,
        preview_token,
        delete_files=body.delete_files,
        delete_folder=body.delete_folder,
    )
    if len(body.series_ids) > 1 and (body.delete_files or body.delete_folder):
        staged = await SeriesService.stage_series_files(
            session,
            body.series_ids,
            delete_folder=body.delete_folder,
            trash_dir=trash_dir,
            review=review,
        )
    elif len(body.series_ids) > 1:
        await check_series_arc_work(session, body.series_ids)
    deleted = 0
    skipped = 0
    for sid in body.series_ids:
        try:
            await SeriesService.delete(
                session,
                sid,
                delete_files=body.delete_files,
                delete_folder=body.delete_folder,
                staged=staged,
                trash_dir=trash_dir,
                review=review,
            )
            deleted += 1
        except NotFoundError:
            skipped += 1
    committed_event(
        session,
        logger,
        "bulk_delete_series",
        deleted=deleted,
        skipped=skipped,
        outcome="partial" if skipped else "committed",
    )
    return {"deleted": deleted, "skipped": skipped}


@router.post("/delete-preview")
async def preview_series_deletion(
    body: SeriesDeleteContextRequest, _user: AuthenticatedUser, session: DbSession
) -> DeletePreview:
    return await DeleteScope.series(body.series_ids).preview(session, _user.id)


@router.post("/delete-context", response_model=SeriesDeleteContextResponse, status_code=200)
async def build_series_delete_context(
    body: SeriesDeleteContextRequest,
    _user: AuthenticatedUser,
    session: DbSession,
) -> SeriesDeleteContextResponse:
    """Build truthful delete-modal context from the real filesystem state."""
    context = await SeriesService.build_delete_context(session, body.series_ids)
    return SeriesDeleteContextResponse(
        trash_enabled=await resolve_configured_utility_trash_dir(session) is not None,
        series_count=context.series_count,
        linked_file_count=context.linked_file_count,
        managed_file_count=context.managed_file_count,
        referenced_file_count=context.referenced_file_count,
    )


# ── Folder operations (before /{series_id} to avoid path param conflict) ──


@router.post("/folders/rename-all", status_code=200)
async def rename_all_folders(
    _user: AuthenticatedUser,
    session: DbSession,
) -> dict[str, int]:
    """Rename all series folders to match the current naming template."""
    series_svc = await _build_series_service(session)
    return await series_svc.rename_all_series_folders(session)


# ── Detail ────────────────────────────────────────────────────────────


@router.get("/{series_id}", response_model=SeriesResponse)
async def get_series(
    series_id: int,
    _user: AuthenticatedUser,
    session: DbSession,
) -> SeriesResponse:
    """Get full series detail by ID."""
    return await _load_series_response(session, series_id)


# ── Create ────────────────────────────────────────────────────────────


@router.post("", response_model=SeriesResponse, status_code=201)
async def add_series(
    body: SeriesCreate | SourceSeriesCreate,
    _user: AuthenticatedUser,
    session: DbSession,
    request: Request,
    response: Response,
) -> SeriesResponse:
    """Add a source-selected series, retaining the legacy ComicVine request."""
    search_on_add = await load_search_on_add_default(session)
    if body.search_on_add is not None and body.search_on_add != search_on_add:
        raise ValidationError("Search on add is now controlled by the global import policy.")

    if isinstance(body, SourceSeriesCreate):
        if body.create_series_json:
            await require_interactive_auth(request, _user)
        actor_user_id = _user.id
        if body.whats_new_selection is not None:
            if not get_settings().metadata_whats_new_actions_enabled:
                raise HTTPException(404, "Release discovery actions are not enabled.")
            await require_interactive_auth(request, _user)
            try:
                selected = await validate_release_selection(session, body.whats_new_selection)
                if body.whats_new_existing_link is not None and selected.locg_series_id is None:
                    raise WhatsNewSelectionError("This release has no stable series ID to link.")
            except WhatsNewSelectionError as exc:
                raise HTTPException(409, str(exc)) from exc
        gcd_enabled = get_settings().metadata_gcd_api_v2_enabled
        runtime = await load_source_runtime(session, gcd_api_enabled=gcd_enabled)
        await session.rollback()
        try:
            bundle = await fetch_source_series_bundle(
                MetadataSourceRegistry(
                    runtime,
                    gcd_api_enabled=gcd_enabled,
                    read_cache=source_read_cache(session),
                    revalidate_reads=True,
                ),
                body.source,
                body.external_id,
                source_revision=body.source_revision,
                for_add=True,
            )
            bundle = approve_catalog_review(bundle, body.catalog_review_token)
            # This command owns commit/cleanup; serialize before committing so
            # a failed response cannot leave an unexpected library addition.
            async with source_series_add_transaction(
                session,
                bundle,
                library_root_id=body.library_root_id,
                search_on_add=search_on_add,
                event_bus=get_event_bus(),
                expected_existing_series_id=body.whats_new_existing_link.series_id
                if body.whats_new_existing_link
                else None,
            ) as result:
                if body.whats_new_selection is not None:
                    await link_confirmed_release(
                        session,
                        body.whats_new_selection,
                        result.series.id,
                        actor_user_id,
                        reviewed_link=body.whats_new_existing_link,
                    )
                record = await _load_series_response(session, result.series.id)
            if body.create_series_json:
                outcome = (
                    await create_added_series_sidecar(session, result)
                    if result.created
                    else "existing"
                )
                response.headers["X-Pullbox-Series-Json"] = outcome
                logger.info("series_add_sidecar_result", series_id=record.id, outcome=outcome)
            return record
        except SeriesAdoptionError as exc:
            if exc.status is SourceStatus.RATE_LIMITED:
                reason = source_access_detail(
                    SourceOutcome(
                        source=body.source,
                        status=exc.status,
                        retry_after_seconds=exc.retry_after_seconds,
                    )
                )
                raise HTTPException(
                    409,
                    f"{SOURCE_LABELS[body.source]}: {reason}. Select Retry preview to continue.",
                ) from exc
            raise HTTPException(409, str(exc)) from exc
        except (
            WhatsNewSelectionError,
            IdentityAttachmentConflictError,
            IdentityReviewRequiredError,
        ) as exc:
            raise HTTPException(409, str(exc)) from exc

    series_svc = await _build_series_service(session)

    series = await series_svc.add_from_comicvine(
        session,
        body.comicvine_id,
        body.library_root_id,
        search_on_add=search_on_add,
    )
    await session.flush()
    return await _load_series_response(session, series.id)


class CompletionSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: MetadataSource | None = None
    external_id: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,254}$")


class ConfirmCompletion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: MetadataSource
    external_id: str = Field(pattern=r"^[1-9][0-9]{0,254}$")
    token: str = Field(pattern=r"^[0-9a-f]{64}$")


async def _complete_series(
    session: DbSession, series_id: int, actor_id: int, body: CompletionSelection | ConfirmCompletion
) -> series_completion.CompletionPreview:
    try:
        source, external_id = await series_completion.completion_target(
            session, series_id, body.source, body.external_id
        )
        gcd_enabled = get_settings().metadata_gcd_api_v2_enabled
        preview = isinstance(body, CompletionSelection)
        runtime = await load_source_runtime(
            session,
            gcd_api_enabled=gcd_enabled,
            sources=frozenset(series_completion.completion_sources(source, preview=preview)),
        )
        await session.rollback()
        registry = MetadataSourceRegistry(
            runtime, gcd_api_enabled=gcd_enabled, read_cache=source_read_cache(session)
        )
        bundle = await series_completion.completion_catalog(
            registry, source, external_id, preview=preview
        )
        if isinstance(body, ConfirmCompletion):
            plan = await series_completion.apply_completion(
                session, series_id, bundle, actor_id=actor_id, token=body.token
            )
            committed_event(
                session,
                logger,
                "series_catalog_completed",
                series_id=series_id,
                source=source.value,
                added=len(plan.additions),
                existing=plan.existing,
            )
            return plan
        return await series_completion.preview_completion(
            session, series_id, bundle, actor_id=actor_id
        )
    except (SeriesAdoptionError, series_completion.CompletionError) as exc:
        raise HTTPException(409, str(exc)) from exc
    except (IntegrityError, ValidationError, ValueError) as exc:
        logger.warning(
            "series_completion_conflict", series_id=series_id, error_type=type(exc).__name__
        )
        raise HTTPException(
            409,
            "The issue catalog could not be verified. Review the provider links on Series Details.",
        ) from exc


@router.post("/{series_id}/completion/preview")
async def preview_completion(
    series_id: int, body: CompletionSelection, user: InteractiveOperatorUser, session: DbSession
) -> series_completion.CompletionPreview:
    return await _complete_series(session, series_id, user.id, body)


@router.post("/{series_id}/completion")
async def confirm_completion(
    series_id: int, body: ConfirmCompletion, user: InteractiveOperatorUser, session: DbSession
) -> dict[str, int]:
    plan = await _complete_series(session, series_id, user.id, body)
    return {"id": series_id, "added": len(plan.additions)}


# ── Update ────────────────────────────────────────────────────────────


@router.put("/{series_id}", response_model=SeriesResponse)
async def update_series(
    series_id: int,
    body: SeriesUpdate,
    _user: AuthenticatedUser,
    session: DbSession,
) -> SeriesResponse:
    """Update series monitoring and lifecycle configuration."""
    series_svc = await _build_series_service(session)

    if body.monitored is not None:
        await series_svc.toggle_monitoring(session, series_id, body.monitored)
    if "status_override" in body.model_fields_set:
        await series_svc.set_status_override(session, series_id, body.status_override)

    return await _load_series_response(session, series_id)


# ── Delete ────────────────────────────────────────────────────────────


@router.delete("/{series_id}", status_code=204)
async def delete_series(
    series_id: int,
    _user: AuthenticatedUser,
    session: DbSession,
    preview_token: DeletionToken,
) -> None:
    """Remove a series from the library."""
    review = await DeleteScope.series([series_id]).confirm(
        session, _user.id, preview_token, delete_files=False
    )
    await SeriesService.delete(session, series_id, review=review)


# ── Issues for Series ─────────────────────────────────────────────────


@router.get(
    "/{series_id}/issues",
    response_model=PaginatedResponse[IssueListResponse],
)
async def list_series_issues(
    series_id: int,
    _user: AuthenticatedUser,
    session: DbSession,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> PaginatedResponse[IssueListResponse]:
    """List all issues for a series with pagination."""
    from pullbox.services.issue_service import IssueService

    # Verify series exists
    series = await session.get(Series, series_id)
    if not series:
        raise NotFoundError("Series", series_id)

    issues, total = await IssueService.get_for_series(session, series_id, limit, offset)
    issue_mapper = inspect(Issue)
    items = [
        IssueListResponse.model_validate(
            {
                **{c.key: getattr(i, c.key) for c in issue_mapper.columns},
                "issue_number_text": i.effective_issue_number_text,
                "has_file": i.library_file is not None,
            }
        )
        for i in issues
    ]
    return PaginatedResponse[IssueListResponse](
        items=items,
        total=total,
        limit=limit,
        offset=offset,
        has_more=(offset + limit) < total,
    )


# ── Actions ───────────────────────────────────────────────────────────


@router.post("/{series_id}/search", status_code=200)
async def search_series(
    series_id: int,
    request: Request,
    response: Response,
    _user: AuthenticatedUser,
    session: DbSession,
) -> dict[str, object]:
    """Trigger an async background search for all wanted issues in a series."""
    # Verify series exists
    series = await session.get(Series, series_id)
    if not series:
        raise NotFoundError("Series", series_id)

    targets = await load_series_wanted_search_targets(session, series_id, manual=True)
    if not targets:
        message = "No wanted issues to search"
        if request.headers.get("HX-Request"):
            response.headers["HX-Trigger"] = json.dumps(
                {"toast": {"message": message, "level": "info"}}
            )
        return {
            "series_id": series_id,
            "issues_to_search": 0,
            "status": "no_wanted",
            "message": message,
        }

    # Launch background task
    task_id = f"search_series_{series_id}_{int(time.time())}"
    pending_logs: list[SearchLog] = []
    for target in targets:
        pending_logs.append(
            SearchLog(
                issue_id=target.issue_id,
                series_title=target.series_title,
                issue_number=target.issue_number,
                search_type=SearchType.BULK,
                results_found=0,
                results_grabbed=0,
                results_queued=0,
                results_rejected=0,
                details={
                    **search_identity(target),
                    "run_state": "running",
                    "search_scope": "series",
                    "task_id": task_id,
                    "series_id": series_id,
                    "results_count": 0,
                },
                best_confidence=None,
            )
        )
    session.add_all(pending_logs)
    await session.flush()
    pending_log_ids_by_issue = {log.issue_id: log.id for log in pending_logs}
    await session.commit()

    task = asyncio.create_task(
        search_series_issues(
            series_id,
            manual=True,
            pending_log_ids_by_issue=pending_log_ids_by_issue,
        )
    )
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)

    message = "Search started for " + str(len(targets)) + " issues"
    if request.headers.get("HX-Request"):
        response.headers["HX-Trigger"] = json.dumps(
            {"toast": {"message": message, "level": "success"}}
        )

    logger.info(
        "series_search_launched",
        series_id=series_id,
        task_id=task_id,
        issues_to_search=len(targets),
    )
    return {
        "task_id": task_id,
        "series_id": series_id,
        "issues_to_search": len(targets),
        "status": "started",
        "message": message,
    }


@router.post("/{series_id}/refresh", response_model=SeriesRefreshResponse)
async def refresh_series(
    series_id: int,
    request: Request,
    response: Response,
    _user: AuthenticatedUser,
    session: DbSession,
) -> SeriesRefreshResponse | JSONResponse:
    """Refresh metadata and the issue catalog from configured, verified sources."""
    from pullbox.api.v1 import locg_links
    from pullbox.services.metadata_series_refresh import (
        SeriesRefreshError,
        source_series_refresh_transaction,
    )

    series = await session.get(Series, series_id)
    if series is None:
        raise NotFoundError("Series", series_id)
    if series.issue_catalog_state == IssueCatalogState.HYDRATING:
        raise HTTPException(
            status_code=409,
            detail="Initial metadata sync is already in progress.",
        )
    from pullbox.services import series_provider_sync
    from pullbox.services.metadata_sync import before_sync, queue_series_sync
    from pullbox.utilities.router import _get_manager, _schedule_dispatch

    interactive = getattr(request.state, "auth_method", None) in {"session", "local_bypass"}
    queue = getattr(request.scope.get("app"), "state", None)
    sync_queue = getattr(queue, "series_sync", None) if interactive else None
    username = _user.username
    before = await before_sync(session, series_id, include_sidecars=True) if interactive else None
    if sync_queue and request.headers.get("X-Pullbox-Series-Sync") == "background":
        try:
            run = await series_provider_sync.enqueue(
                session, series_id, username, linked=False, before=before, include_catalog=True
            )
            await session.commit()
        except series_provider_sync.SyncBusyError as exc:
            raise HTTPException(409, str(exc)) from exc
        sync_queue.changed.set()
        return JSONResponse(
            run.model_dump(mode="json"),
            status_code=202,
            headers={"X-Pullbox-Series-Sync": "queued"},
        )
    queued = False
    locg = locg_links.get_discovery(request) if interactive and "app" in request.scope else None
    try:
        async with source_series_refresh_transaction(
            session,
            series_id,
            locg=locg,
            stepwise=bool(locg and request.headers.get("X-Pullbox-Catalog-Steps") == "1"),
        ) as result:
            record = await _load_series_response(session, series_id)
            refreshed = SeriesRefreshResponse(
                **record.model_dump(),
                notices=result.notices,
                locg_linked_count=result.locg_linked_count,
            )
            if sync_queue:
                await series_provider_sync.enqueue(
                    session, series_id, username, linked=False, before=before
                )
                response.headers["X-Pullbox-Series-Sync"] = "queued"
            elif (
                before is not None and (after := await before_sync(session, series_id)) is not None
            ):
                queued = await queue_series_sync(
                    session, _get_manager(), username, before, after, check_existing=True
                )
    except CatalogPendingError as pending:
        return JSONResponse({"catalog_progress": pending.progress}, status_code=202)
    except series_provider_sync.SyncBusyError as exc:
        raise HTTPException(409, str(exc)) from exc
    except SeriesRefreshError as exc:
        detail = " ".join((str(exc), *exc.notices))
        raise HTTPException(status_code=409, detail=detail) from exc
    if sync_queue:
        sync_queue.changed.set()
    if queued:
        _schedule_dispatch(_get_manager())
    if interactive:
        sidecars = await sync_refreshed_series_sidecars(
            session, series_id, previous_values=before.values if before else None
        )
        if sidecars is not None:
            response.headers["X-Pullbox-Series-Json"] = sidecars.outcome
            if sidecars.counts is not None:
                response.headers["X-Pullbox-Series-Json-Counts"] = json.dumps(sidecars.counts)
            logger.info(
                "series_refresh_sidecar_result",
                series_id=series_id,
                outcome=sidecars.outcome,
                folders=sidecars.counts,
            )
    return refreshed


@router.post("/{series_id}/rename-folder", status_code=200)
async def rename_series_folder(
    series_id: int,
    _user: AuthenticatedUser,
    session: DbSession,
) -> dict[str, str | None]:
    """Rename a single series folder to match the current naming template."""
    series_svc = await _build_series_service(session)
    new_path = await series_svc.rename_series_folder(session, series_id)
    return {"new_path": new_path}
