"""API v2 provider discovery and reviewed additions. No implicit acquisition."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from sqlalchemy.exc import IntegrityError

from pullbox.api.deps import DbSession, Settings, get_request_session_factory
from pullbox.api.v1 import locg_links as locg
from pullbox.api.v2.access import Require
from pullbox.api.v2.catalog_edits import write
from pullbox.api.v2.metadata_workflows import Publisher, publish
from pullbox.api.v2.provider_discovery import Editor, _registry
from pullbox.core.api_keys import ApiScope
from pullbox.core.events import get_event_bus
from pullbox.core.exceptions import PullboxError, ValidationError
from pullbox.core.library_policy import load_search_on_add_default
from pullbox.core.metadata_identity_state import IdentityReviewRequiredError
from pullbox.providers.metadata.locg import (
    CatalogPendingError,
    CatalogPreviewError,
    LocgPausedError,
)
from pullbox.schemas.api_additions import (
    AddApproval,
    Added,
    AddKind,
    AddOptions,
    AddReview,
    ArcChoice,
    LocgChoice,
    LocgResults,
    LocgSearch,
    PendingCatalog,
    SearchApproval,
    SeriesChoice,
)
from pullbox.schemas.metadata_sources import (
    SeriesDiscoveryQuery,
    SeriesDiscoveryRead,
    SourceCapability,
    StoryArcDiscoveryQuery,
    StoryArcDiscoveryRead,
)
from pullbox.services import api_additions as adds
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.locg_series_add import add_locg_series
from pullbox.services.metadata_arc_commands import source_arc_add_transaction
from pullbox.services.metadata_series_add import source_series_add_transaction
from pullbox.services.metadata_series_adoption import SourceSeriesBundle
from pullbox.services.series_sidecar import create_added_series_sidecar
from pullbox.services.story_arc_file_defaults import load_story_arc_file_defaults
from pullbox.services.story_arc_placement_integration import StoryArcPlacementIntegrationError
from pullbox.services.story_arc_service import StoryArcServiceError

router = APIRouter(prefix="/add")
acquire = Require(*publish.scopes, ApiScope.ACQUISITION)


@contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except LocgPausedError as exc:
        raise PullboxError(
            "LOCG is paused. Check Metadata settings.", "PROVIDER_PAUSED", 429
        ) from exc
    except (
        CatalogPreviewError,
        ValueError,
        ValidationError,
        StoryArcServiceError,
        StoryArcPlacementIntegrationError,
        IdentityReviewRequiredError,
        IntegrityError,
        OSError,
    ) as exc:
        raise PullboxError(
            "Check the selected catalog, destination and current library before previewing again.",
            "ADD_CONFLICT",
            409,
        ) from exc


@router.get("/options", openapi_extra=write.schema)
async def options(
    request: Request, session: DbSession, settings: Settings, key: Editor
) -> AddOptions:
    with _errors():
        registry = await _registry(session, settings)
        sources = registry.ordered_sources()
        result = AddOptions(
            roots=await adds.destinations(session),
            series_sources=[
                s
                for s in sources
                if registry.source_availability(s, SourceCapability.SERIES_SEARCH) is None
            ],
            arc_sources=[
                s
                for s in sources
                if registry.source_availability(s, SourceCapability.STORY_ARC_SEARCH) is None
            ],
            locg_enabled=locg.get_discovery(request) is not None,
            search_on_add=await load_search_on_add_default(session),
            arc_file_policy=(await load_story_arc_file_defaults(session)).summary_label,
        )
        await write(session, request.headers.get("X-API-Key"))
        return result


@router.post("/series/search", openapi_extra=write.schema)
async def series_search(
    request: Request,
    session: DbSession,
    settings: Settings,
    key: Editor,
    body: SeriesDiscoveryQuery,
) -> SeriesDiscoveryRead:
    with _errors():
        registry = await _registry(session, settings)
        result = await registry.discover(body, keep_source_rows=True)
        await write(session, request.headers.get("X-API-Key"))
        return result


@router.post("/story-arcs/search", openapi_extra=write.schema)
async def arc_search(
    request: Request,
    session: DbSession,
    settings: Settings,
    key: Editor,
    body: StoryArcDiscoveryQuery,
) -> StoryArcDiscoveryRead:
    with _errors():
        registry = await _registry(session, settings)
        result = await registry.discover_arcs(body)
        await write(session, request.headers.get("X-API-Key"))
        return result


@router.post("/series/locg/search", openapi_extra=write.schema)
async def locg_search(
    request: Request, session: DbSession, key: Editor, body: LocgSearch
) -> LocgResults:
    with _errors():
        await session.rollback()
        result = await adds.discover_locg(locg.discovery(request), body)
        await write(session, request.headers.get("X-API-Key"))
        return result


async def _plan(
    request: Request,
    session: DbSession,
    settings: Settings,
    key: ApiPrincipal,
    choice: adds.Selection,
    previous: adds.Ticket | None = None,
) -> adds.Plan:
    root, stamp = await adds.destination(
        session, choice, previous.destination if previous else None
    )
    if isinstance(choice, LocgChoice):
        await session.rollback()
        return await adds.plan_locg(
            session, locg.discovery(request), key, choice, root, stamp, previous
        )
    await adds.require_new_catalog(session, choice)
    registry = await _registry(session, settings)
    registry.revalidate_reads = True
    return await adds.plan_source(session, registry, key, choice, root, stamp, previous)


@router.post(
    "/series/preview", openapi_extra=write.schema, responses={202: {"model": PendingCatalog}}
)
async def series_preview(
    request: Request,
    response: Response,
    session: DbSession,
    settings: Settings,
    key: Editor,
    body: SeriesChoice | LocgChoice,
) -> AddReview | PendingCatalog:
    with _errors():
        try:
            plan = await _plan(request, session, settings, key, body)
        except CatalogPendingError as pending:
            await write(session, request.headers.get("X-API-Key"))
            response.status_code = 202
            return PendingCatalog.model_validate(pending.progress)
        await write(session, request.headers.get("X-API-Key"))
        return plan.review


@router.post("/story-arcs/preview", openapi_extra=write.schema)
async def arc_preview(
    request: Request, session: DbSession, settings: Settings, key: Editor, body: ArcChoice
) -> AddReview:
    with _errors():
        plan = await _plan(request, session, settings, key, body)
        await write(session, request.headers.get("X-API-Key"))
        return plan.review


async def _add(
    request: Request,
    session: DbSession,
    settings: Settings,
    tasks: BackgroundTasks,
    key: ApiPrincipal,
    kind: AddKind,
    body: AddApproval,
) -> Added:
    ticket = adds.decision(key, kind, body.confirmation)
    choice = ticket.choice(kind)
    files = choice.place_files if isinstance(choice, ArcChoice) else choice.create_folder
    if (
        choice.search != isinstance(body, SearchApproval)
        or files != body.confirm_write
        or ticket.exclusions != body.confirm_exclusions
    ):
        raise PullboxError(
            "Approve only the actions in this preview.", "ADD_APPROVAL_REQUIRED", 409
        )
    plan = await _plan(request, session, settings, key, choice, ticket)
    await session.rollback()

    async def check() -> None:
        # Catalog reads release the original snapshot. Recheck access in the writer transaction.
        required = acquire if choice.search else publish
        await required(session, request.headers.get("X-API-Key"))
        await adds.destination(session, choice, ticket.destination)

    data = plan.data
    if isinstance(choice, SeriesChoice) and isinstance(data, SourceSeriesBundle):
        async with source_series_add_transaction(
            session,
            data,
            library_root_id=choice.library_root_id,
            search_on_add=choice.search,
            event_bus=get_event_bus() if choice.search else None,
            create_folder=choice.create_folder,
            before_adopt=check,
        ) as added:
            if not added.created:
                raise ValueError("Already added")
            result = Added(
                id=added.series.id, monitored=added.series.monitored, search_requested=choice.search
            )
        if choice.create_series_json:
            result.sidecar = await create_added_series_sidecar(session, added)
        return result
    if isinstance(choice, LocgChoice) and isinstance(data, adds.LocgPlan):
        book = await add_locg_series(
            session,
            data.selection,
            key.user_id,
            data.token,
            before_adopt=check,
            root_id=choice.library_root_id,
            monitored=choice.search,
            create_folder=choice.create_folder,
            create_series_json=choice.create_series_json,
        )
        return Added(
            id=book.series_id,
            monitored=choice.search,
            search_requested=choice.search,
            sidecar=book.sidecar,
        )
    if isinstance(choice, ArcChoice) and isinstance(data, adds.ArcPlan):
        async with source_arc_add_transaction(
            session, data.catalog, data.command, logical_only=not choice.place_files
        ) as arc:
            await check()
            if arc.search_on_add != choice.search:
                raise ValueError("Search policy changed")
            result = Added(
                id=arc.arc.id,
                monitored=arc.arc.monitored,
                search_requested=arc.search_on_add,
                placements_requested=arc.initial_placements,
            )
        if arc.search_on_add:
            from pullbox.tasks.story_arc_search_task import schedule_story_arc_search

            schedule_story_arc_search(result.id)
        if arc.initial_placements:
            from pullbox.services.story_arc_catalog_placement import run_catalog_initial_placements

            tasks.add_task(
                run_catalog_initial_placements,
                result.id,
                session_factory=get_request_session_factory(request),
            )
        return result
    raise ValueError("Review this catalog again")


@router.post("/{kind}/confirm", status_code=201, openapi_extra=publish.schema)
async def confirm(
    request: Request,
    session: DbSession,
    settings: Settings,
    tasks: BackgroundTasks,
    key: Publisher,
    kind: AddKind,
    body: AddApproval,
) -> Added:
    with _errors():
        return await _add(request, session, settings, tasks, key, kind, body)


@router.post("/{kind}/confirm-and-search", status_code=201, openapi_extra=acquire.schema)
async def confirm_and_search(
    request: Request,
    session: DbSession,
    settings: Settings,
    tasks: BackgroundTasks,
    key: Annotated[ApiPrincipal, Depends(acquire)],
    kind: AddKind,
    body: SearchApproval,
) -> Added:
    with _errors():
        return await _add(request, session, settings, tasks, key, kind, body)
