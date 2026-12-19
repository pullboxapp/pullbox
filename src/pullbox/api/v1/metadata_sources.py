"""Metadata source configuration, discovery and explicit connection checks."""

import asyncio
from datetime import UTC, datetime
from typing import Annotated, Literal

import structlog
from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from fastapi.responses import PlainTextResponse, RedirectResponse
from pydantic import ValidationError

from pullbox.api.deps import AuthenticatedUser, DbSession, InteractiveOperatorUser, Settings
from pullbox.core.exceptions import ConfigurationError
from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.models.library import LibraryRoot
from pullbox.providers.metadata.gcd_api_v2 import GCD_API_ORIGIN
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.providers.metadata.gcd_thumbnail import ThumbnailCache, fetch_thumbnail
from pullbox.schemas.metadata_sources import (
    DeferredMetadataRead,
    GcdCatalogHistory,
    GcdCatalogRestore,
    GcdSignInRequest,
    MetadataFetch,
    MetadataPage,
    ProviderIssueRead,
    ProviderTokenCheck,
    ProviderTokenHint,
    SeriesAddPreviewQuery,
    SeriesDiscoveryQuery,
    SeriesIssuePageQuery,
    SeriesIssuePageRead,
    SeriesPreviewRead,
    SeriesSearchResponse,
    SeriesSearchResult,
    SourceAccessRead,
    SourceDescriptor,
    SourceOutcome,
    SourcePolicyRead,
    SourcePolicyWrite,
    SourcePriorityWrite,
    SourceStatus,
    SourceTestRead,
    StoryArcDiscoveryQuery,
    StoryArcDiscoveryRead,
    StoryArcIssuePageQuery,
    StoryArcPreviewQuery,
    StoryArcPreviewRead,
)
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.services.gcd_local_activation import (
    activate_validated_candidate,
    catalog_history,
    keep_usable_previous,
    restore_previous_catalog,
    validate_for_request,
)
from pullbox.services.gcd_sign_in import sign_in_gcd
from pullbox.services.metadata_account_admission import account_key
from pullbox.services.metadata_arc_preview import preview_source_arc
from pullbox.services.metadata_discovery import (
    MetadataSourceError,
    MetadataSourceRegistry,
    describe_source_policies,
)
from pullbox.services.metadata_provider_pages import PageKind, metron_page, result_page
from pullbox.services.metadata_read_cache import source_read_cache
from pullbox.services.metadata_series_adoption import SeriesAdoptionError
from pullbox.services.metadata_series_artwork import representative_series_cover
from pullbox.services.metadata_series_preview import preview_series_folder, preview_source_series
from pullbox.services.metadata_source_notices import source_access_detail
from pullbox.services.metadata_source_reads import read_gcd_cover
from pullbox.services.metadata_source_status import deferred_work, source_status
from pullbox.services.metadata_sources import (
    SourceConfigurationConflictError,
    SourceRuntime,
    default_policy,
    load_source_runtime,
    read_source_policies,
    record_source_health,
    save_source_policy,
    save_source_priorities,
    settings_token,
)
from pullbox.services.provider_artwork import browser_cover, ticket_artwork
from pullbox.services.series_metadata_links import SOURCE_LABELS

router = APIRouter(prefix="/metadata", tags=["metadata"])
logger = structlog.get_logger(__name__)


@router.get("/artwork/{ticket}", response_class=Response, include_in_schema=False)
async def search_artwork(ticket: str, request: Request, _user: InteractiveOperatorUser) -> Response:
    if not hasattr(request.app.state, "artwork_slots"):
        request.app.state.artwork_slots = asyncio.Semaphore(4)
    async with request.app.state.artwork_slots:
        pixels = await ticket_artwork(ticket)
    if pixels is None:
        raise HTTPException(404, "Cover unavailable.")
    return Response(
        content=pixels, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=180"}
    )


async def _preview_root(session: DbSession, root_id: int) -> LibraryRoot:
    root = await session.get(LibraryRoot, root_id, populate_existing=True)
    if root is None or not root.enabled or not root.allow_managed_writes:
        raise HTTPException(409, "Choose an enabled managed library root, then retry the preview.")
    return root


async def _require_source_revision(
    session: DbSession,
    source: MetadataSource,
    revision: int,
    *,
    subject: Literal["series", "story arc"] = "series",
) -> None:
    policies = await read_source_policies(session)
    if next(policy.revision for policy in policies if policy.source is source) != revision:
        raise HTTPException(409, f"Metadata source settings changed. Preview the {subject} again.")


@router.post("/story-arcs/search", response_model=StoryArcDiscoveryRead)
async def search_story_arcs(
    body: StoryArcDiscoveryQuery, session: DbSession, _user: AuthenticatedUser, settings: Settings
) -> StoryArcDiscoveryRead:
    runtime = await load_source_runtime(
        session, gcd_api_enabled=settings.metadata_gcd_api_v2_enabled
    )
    await session.rollback()
    return await MetadataSourceRegistry(
        runtime,
        gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
        read_cache=source_read_cache(session),
    ).discover_arcs(body)


@router.post("/story-arcs/preview", response_model=StoryArcPreviewRead)
async def preview_story_arc(
    body: StoryArcPreviewQuery, session: DbSession, _user: AuthenticatedUser, settings: Settings
) -> StoryArcPreviewRead:
    runtime = await load_source_runtime(
        session, gcd_api_enabled=settings.metadata_gcd_api_v2_enabled
    )
    await session.rollback()
    result = await preview_source_arc(
        MetadataSourceRegistry(
            runtime,
            gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
            read_cache=source_read_cache(session),
        ),
        body.source,
        body.external_id,
    )
    await _require_source_revision(
        session, body.source, result.source_revision, subject="story arc"
    )
    return result


@router.post("/story-arcs/issues", response_model=MetadataFetch[MetadataPage[ProviderIssueRead]])
async def story_arc_issues(
    body: StoryArcIssuePageQuery, session: DbSession, _user: AuthenticatedUser, settings: Settings
) -> MetadataFetch[MetadataPage[ProviderIssueRead]]:
    runtime = await load_source_runtime(
        session, gcd_api_enabled=settings.metadata_gcd_api_v2_enabled
    )
    if (
        next(item.policy.revision for item in runtime if item.policy.source is body.source)
        != body.source_revision
    ):
        raise HTTPException(409, "Metadata source settings changed. Preview the story arc again.")
    await session.rollback()
    result = await MetadataSourceRegistry(
        runtime,
        gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
        read_cache=source_read_cache(session),
    ).story_arc_issues(body.source, body.external_id, page=body.page)
    await _require_source_revision(session, body.source, body.source_revision, subject="story arc")
    return result


@router.post("/series/preview", response_model=SeriesPreviewRead)
async def preview_series(
    body: SeriesAddPreviewQuery, session: DbSession, _user: AuthenticatedUser, settings: Settings
) -> SeriesPreviewRead:
    if body.library_root_id is not None:
        await _preview_root(session, body.library_root_id)
    runtime = await load_source_runtime(
        session, gcd_api_enabled=settings.metadata_gcd_api_v2_enabled
    )
    await session.rollback()
    try:
        result = await preview_source_series(
            MetadataSourceRegistry(
                runtime,
                gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
                read_cache=source_read_cache(session),
                revalidate_reads=body.revalidate,
            ),
            body.source,
            body.external_id,
        )
    except SeriesAdoptionError as exc:
        raise HTTPException(409, str(exc)) from exc
    await _require_source_revision(session, body.source, result.source_revision)
    if body.library_root_id is not None:
        root = await _preview_root(session, body.library_root_id)
        if result.series.data is not None:
            try:
                result.folder_preview = await preview_series_folder(
                    session, result.series.data, root
                )
            except (ConfigurationError, ValueError) as exc:
                raise HTTPException(
                    409, "Check this library root's naming settings, then retry the preview."
                ) from exc
    series = result.series.data
    if series and series.image_url:
        cover = browser_cover(series.image_url)
        if cover != series.image_url:
            # Never replace a cached provider URL with a short-lived browser ticket.
            result.series = result.series.model_copy(
                update={"data": series.model_copy(update={"image_url": cover})}
            )
    return result


@router.get(
    "/gcd/series/{external_id}/thumbnail",
    response_class=Response,
    responses={200: {"content": {"image/jpeg": {}}}},
)
async def gcd_search_thumbnail(
    external_id: Annotated[str, Path(pattern=r"^[1-9][0-9]{0,17}$")],
    revision: Annotated[int, Query(ge=0, lt=2**63)],
    request: Request,
    session: DbSession,
    _user: AuthenticatedUser,
    settings: Settings,
) -> Response:
    if not settings.metadata_gcd_api_v2_enabled:
        raise HTTPException(404, "GCD thumbnail unavailable.")
    source = MetadataSource.GCD_API_V2
    runtime = await load_source_runtime(session, gcd_api_enabled=True)
    selected = next(item for item in runtime if item.policy.source is source)
    if selected.policy.revision != revision:
        raise HTTPException(409, "GCD settings changed. Search again.")
    if (
        not selected.policy.enabled
        or selected.unavailable is not None
        or selected.credential is None
    ):
        raise HTTPException(404, "GCD thumbnail unavailable.")
    await session.rollback()

    async def load() -> bytes | None:
        result = await read_gcd_cover(
            MetadataSourceRegistry(runtime, gcd_api_enabled=True), external_id
        )
        return (
            await fetch_thumbnail(result.data)
            if result.status is SourceStatus.OK and result.data
            else None
        )

    if not hasattr(request.app.state, "gcd_search_thumbnails"):
        request.app.state.gcd_search_thumbnails = ThumbnailCache(settings.data_dir)
    pixels = await request.app.state.gcd_search_thumbnails.get(
        (account_key(selected), revision, external_id), load
    )
    if pixels is None:
        raise HTTPException(404, "GCD thumbnail unavailable.")
    await _require_source_revision(session, source, revision)
    return Response(
        content=pixels, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"}
    )


@router.post("/series/issues", response_model=SeriesIssuePageRead)
async def series_issues(
    request: Request,
    body: SeriesIssuePageQuery,
    session: DbSession,
    _user: AuthenticatedUser,
    settings: Settings,
) -> SeriesIssuePageRead:
    runtime = await load_source_runtime(
        session, gcd_api_enabled=settings.metadata_gcd_api_v2_enabled
    )
    if (
        next(item.policy.revision for item in runtime if item.policy.source is body.source)
        != body.source_revision
    ):
        raise HTTPException(409, "Metadata source settings changed. Preview the series again.")
    await session.rollback()
    result = await MetadataSourceRegistry(
        runtime,
        gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
        read_cache=source_read_cache(session),
    ).issues(body.source, body.external_id, page=body.page)
    await _require_source_revision(session, body.source, body.source_revision)
    cover = None
    if body.page == 1 and result.status is SourceStatus.OK and result.data is not None:
        cover = representative_series_cover(body.source, body.external_id, result.data.results)
    return SeriesIssuePageRead(
        **result.model_dump(),
        series_cover_url=browser_cover(
            cover, search=request.headers.get("X-Pullbox-Thumbnail") == "1"
        )
        if cover
        else None,
    )


@router.get("/sources", response_model=list[SourceDescriptor])
async def sources(
    session: DbSession, _user: InteractiveOperatorUser, settings: Settings
) -> list[SourceDescriptor]:
    return await source_status(session, gcd_api_enabled=settings.metadata_gcd_api_v2_enabled)


@router.get("/sources/gcd_local/catalogs", response_model=GcdCatalogHistory)
async def gcd_catalogs(session: DbSession, _user: InteractiveOperatorUser) -> GcdCatalogHistory:
    return await catalog_history(session)


@router.post("/sources/gcd_local/catalogs/restore", response_model=SourcePolicyRead)
async def restore_gcd_catalog(
    body: GcdCatalogRestore,
    session: DbSession,
    user: InteractiveOperatorUser,
) -> SourcePolicyRead:
    user_id = user.id
    try:
        result = await restore_previous_catalog(session, body)
        await session.commit()
    except SourceConfigurationConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    logger.info("gcd_local_catalog_restored", revision=result.revision, user_id=user_id)
    return result


@router.get("/retries", response_model=PaginatedResponse[DeferredMetadataRead])
async def retries(
    session: DbSession,
    _user: InteractiveOperatorUser,
    settings: Settings,
    source: MetadataSource | None = None,
    limit: int = Query(default=10, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1_000_000),
) -> PaginatedResponse[DeferredMetadataRead]:
    return await deferred_work(
        session,
        source=source,
        limit=limit,
        offset=offset,
        gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
    )


@router.put("/priorities", response_model=list[SourceDescriptor])
async def save_priorities(
    body: SourcePriorityWrite, session: DbSession, user: InteractiveOperatorUser, settings: Settings
) -> list[SourceDescriptor]:
    try:
        await save_source_priorities(session, body)
    except SourceConfigurationConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    logger.info("metadata_source_priorities_updated", user_id=user.id)
    return await source_status(session, gcd_api_enabled=settings.metadata_gcd_api_v2_enabled)


def _require_gcd_production_origin(request: Request) -> None:
    if request.headers.get("X-GCD-Credential-Origin") != GCD_API_ORIGIN:
        raise HTTPException(
            400, "Reload Metadata settings before changing credentials for www.comics.org."
        )


@router.post(
    "/sources/gcd_api_v2/production/sign-in",
    response_model=SourceAccessRead,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": GcdSignInRequest.model_json_schema(),
                }
            },
        }
    },
)
async def gcd_sign_in(
    request: Request,
    session: DbSession,
    user: InteractiveOperatorUser,
    settings: Settings,
) -> SourceAccessRead:
    user_id = user.id
    if not settings.metadata_gcd_api_v2_enabled:
        raise HTTPException(400, "GCD API is disabled by the release feature flag.")
    _require_gcd_production_origin(request)
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Use JSON for GCD sign-in.")
    raw = bytearray()
    try:
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 32768:
                raise HTTPException(413, "GCD sign-in input is too large.")
            raw.extend(chunk)
        # Default request-validation errors can echo secret inputs. Keep this scoped.
        try:
            body = GcdSignInRequest.model_validate_json(raw)
        except ValidationError:
            raise HTTPException(
                422, "Enter a GCD username, password, and current settings revision."
            ) from None
    finally:
        raw.clear()
    try:
        result = await sign_in_gcd(session, body, gcd_api_enabled=True)
    except SourceConfigurationConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    except MetadataSourceError as exc:
        message = {
            SourceStatus.AUTHENTICATION_FAILED: (
                "GCD did not accept the sign-in or returned token. Check your GCD credentials."
            ),
            SourceStatus.RATE_LIMITED: "GCD is rate-limited. Wait before signing in again.",
            SourceStatus.TIMEOUT: "GCD sign-in or its connection check timed out. Try again later.",
        }.get(
            exc.status,
            "GCD sign-in or its connection check failed. "
            "The saved source is unchanged; try again later.",
        )
        raise HTTPException(
            {
                SourceStatus.AUTHENTICATION_FAILED: 400,
                SourceStatus.RATE_LIMITED: 429,
                SourceStatus.TIMEOUT: 504,
            }.get(exc.status, 502),
            message,
            headers={"Retry-After": str(exc.retry_after_seconds)}
            if exc.retry_after_seconds
            else None,
        ) from None
    finally:
        body.clear_credentials()
    logger.info("gcd_sign_in_complete", user_id=user_id, revision=result.revision)
    return describe_source_policies([result], gcd_api_enabled=True)[0]


@router.put("/sources/gcd_api_v2/production", response_model=SourceAccessRead)
async def save_gcd_production_source(
    body: SourcePolicyWrite,
    request: Request,
    session: DbSession,
    user: InteractiveOperatorUser,
    settings: Settings,
) -> SourceAccessRead:
    _require_gcd_production_origin(request)
    result = await _save_source(
        MetadataSource.GCD_API_V2, body, request, session, user.id, settings
    )
    return describe_source_policies([result], gcd_api_enabled=settings.metadata_gcd_api_v2_enabled)[
        0
    ]


@router.put("/sources/{source}", response_model=SourcePolicyRead)
async def save_source(
    source: MetadataSource,
    body: SourcePolicyWrite,
    request: Request,
    session: DbSession,
    user: InteractiveOperatorUser,
    settings: Settings,
) -> SourcePolicyRead:
    if source is MetadataSource.GCD_API_V2 and (
        body.credential is not None or body.clear_credential
    ):
        raise HTTPException(400, "Reload Metadata settings to use the production GCD connection.")
    return await _save_source(source, body, request, session, user.id, settings)


async def _wait_for_gcd_disconnect(request: Request) -> None:
    # The JSON body is already parsed. Keep one receiver pending: polling can miss
    # the disconnect while it is being relayed through the HTTP middleware.
    while (await request.receive())["type"] != "http.disconnect":
        continue


async def _save_source(
    source: MetadataSource,
    body: SourcePolicyWrite,
    request: Request,
    session: DbSession,
    user_id: int,
    settings: Settings,
) -> SourcePolicyRead:
    disconnect = None
    try:
        candidate = None
        keep_previous = False
        if source is MetadataSource.GCD_LOCAL and body.enabled:
            disconnect = asyncio.create_task(_wait_for_gcd_disconnect(request))
            await _require_source_revision(session, source, body.revision)
            await session.rollback()
            candidate = await validate_for_request(body.settings.database_path, disconnect)
            keep_previous = await keep_usable_previous(session, candidate)
            # Prove the semantic joins, not just table names, before activation.
            await GcdLocalSource(candidate).check()
        result = await save_source_policy(
            session, source, body, gcd_api_enabled=settings.metadata_gcd_api_v2_enabled
        )
        if candidate is not None:
            assert disconnect is not None
            await activate_validated_candidate(
                session,
                candidate,
                keep_previous=keep_previous,
                disconnect=disconnect,
            )
    except SourceConfigurationConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except MetadataSourceError as exc:
        raise HTTPException(
            400,
            "The GCD database could not pass its catalog read check. "
            "Validate a current official dump.",
        ) from exc
    finally:
        if disconnect is not None:
            disconnect.cancel()
            await asyncio.gather(disconnect, return_exceptions=True)
    logger.info(
        "metadata_source_policy_updated",
        source=source.value,
        revision=result.revision,
        enabled=result.enabled,
        user_id=user_id,
    )
    return result


@router.get("/metron/{kind}/{external_id}/page", response_class=RedirectResponse)
async def open_metron_page(
    kind: PageKind,
    external_id: Annotated[str, Path(pattern=r"^[1-9][0-9]{0,17}$")],
    session: DbSession,
    _user: InteractiveOperatorUser,
    settings: Settings,
) -> Response:
    """Resolve missing slugs on click, using the normal cache, credentials and quota."""
    runtime = await load_source_runtime(
        session, gcd_api_enabled=settings.metadata_gcd_api_v2_enabled
    )
    await session.rollback()
    registry = MetadataSourceRegistry(
        runtime,
        gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
        read_cache=source_read_cache(session),
    )
    source = MetadataSource.METRON_API
    result = (
        await registry.series(source, external_id)
        if kind == "series"
        else await registry.issue(source, external_id)
        if kind == "issue"
        else await registry.story_arc(source, external_id)
    )
    item = result.data
    headers = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}
    if (
        result.status is SourceStatus.OK
        and item is not None
        and item.source is source
        and item.identity_namespace is IdentityNamespace.METRON
        and item.external_id == external_id
        and (url := metron_page(kind, item.resource_url))
    ):
        return RedirectResponse(url, status_code=303, headers=headers)
    return PlainTextResponse(
        "The Metron page is unavailable. Return to your search results and try again later.",
        status_code=503,
        headers=headers,
    )


@router.post("/search", response_model=SeriesSearchResponse)
async def search(
    body: SeriesDiscoveryQuery, session: DbSession, _user: AuthenticatedUser, settings: Settings
) -> SeriesSearchResponse:
    runtime = await load_source_runtime(
        session, gcd_api_enabled=settings.metadata_gcd_api_v2_enabled
    )
    await session.rollback()
    registry = MetadataSourceRegistry(
        runtime,
        gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
        read_cache=source_read_cache(session),
    )
    snapshot = await registry.discover(body)
    rows = [
        SeriesSearchResult.model_validate(row, from_attributes=True) for row in snapshot.results
    ]
    for row in rows:
        row.page_url = result_page(
            "series", row.identity_namespace, row.external_id, row.resource_url
        )
    return SeriesSearchResponse(
        results=rows,
        sources=snapshot.sources,
        access_notices={
            outcome.source: f"{SOURCE_LABELS[outcome.source]}: {detail}."
            for outcome in snapshot.sources
            if (detail := source_access_detail(outcome))
        },
    )


@router.get("/sources/metron_api/token-hint")
async def metron_token_hint(
    session: DbSession, _user: InteractiveOperatorUser, response: Response
) -> ProviderTokenHint:
    return await _token_hint(MetadataSource.METRON_API, session, response)


def _require_gcd_token_controls(request: Request, settings: Settings) -> None:
    if not settings.metadata_gcd_api_v2_enabled:
        raise HTTPException(400, "GCD API is disabled by the release feature flag.")
    _require_gcd_production_origin(request)


@router.get("/sources/gcd_api_v2/production/token-hint")
async def gcd_token_hint(
    request: Request,
    session: DbSession,
    _user: InteractiveOperatorUser,
    response: Response,
    settings: Settings,
) -> ProviderTokenHint:
    _require_gcd_token_controls(request, settings)
    return await _token_hint(MetadataSource.GCD_API_V2, session, response)


async def _token_hint(
    source: MetadataSource, session: DbSession, response: Response
) -> ProviderTokenHint:
    response.headers["Cache-Control"] = "no-store"
    try:
        revision, credential = await settings_token(session, source, read_secret=True)
    except ValueError:
        raise HTTPException(409, "Cannot read the stored token.") from None
    raw = credential.get_secret_value() if credential else ""
    return ProviderTokenHint(revision=revision, suffix=raw[-5:] if len(raw) > 5 else None)


@router.post("/sources/metron_api/test-token")
async def check_metron_token(
    request: Request, session: DbSession, _user: InteractiveOperatorUser
) -> SourceOutcome:
    return await _check_token(MetadataSource.METRON_API, request, session)


@router.post("/sources/gcd_api_v2/production/test-token")
async def check_gcd_token(
    request: Request, session: DbSession, _user: InteractiveOperatorUser, settings: Settings
) -> SourceOutcome:
    _require_gcd_token_controls(request, settings)
    return await _check_token(MetadataSource.GCD_API_V2, request, session)


async def _check_token(
    source: MetadataSource, request: Request, session: DbSession
) -> SourceOutcome:
    # Parse privately: ordinary validation errors can include the submitted credential.
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Use JSON to test a token.")
    raw = bytearray()
    try:
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 32768:
                raise HTTPException(413, "Token input is too large.")
            raw.extend(chunk)
        body = ProviderTokenCheck.model_validate_json(raw)
    except ValidationError:
        raise HTTPException(422, "Enter a valid token and settings revision.") from None
    finally:
        raw.clear()
    try:
        revision, saved = await settings_token(session, source, read_secret=body.credential is None)
    except ValueError:
        return SourceOutcome(source=source, status=SourceStatus.INVALID_CONFIG)
    if revision != body.revision:
        raise HTTPException(409, "Source settings changed. Load saved settings before testing.")
    if source is MetadataSource.METRON_API:
        # Retyping the same token is still a test of the saved account.
        runtime = await load_source_runtime(session, gcd_api_enabled=False)
        current = next(item for item in runtime if item.policy.source is source)
        if current.policy.revision != revision:
            raise HTTPException(409, "Source settings changed. Load saved settings before testing.")
        if current.policy.enabled and (
            body.credential is None or body.credential == current.credential
        ):
            await session.rollback()
            checked_at = datetime.now(UTC)
            outcome = await MetadataSourceRegistry([current]).check(
                source, retry_authentication=True
            )
            recorded = await record_source_health(session, source, revision, outcome, checked_at)
            if not recorded:
                raise HTTPException(
                    409, "Source settings changed. Load saved settings before testing."
                )
            # Settings immediately reads the account and health label together.
            await session.commit()
            return outcome
    await session.rollback()
    # Probe only the chosen token. Do not activate the source or publish draft health.
    policy = default_policy(source)
    policy.enabled = True
    credential = body.credential if body.credential is not None else saved
    if credential is None:
        return SourceOutcome(source=source, status=SourceStatus.UNCONFIGURED)
    return await MetadataSourceRegistry(
        [SourceRuntime(policy, credential)], gcd_api_enabled=source is MetadataSource.GCD_API_V2
    ).check(source, retry_authentication=source is MetadataSource.METRON_API)


@router.post("/sources/{source}/test", response_model=SourceTestRead)
async def test_source(
    source: MetadataSource, session: DbSession, _user: InteractiveOperatorUser, settings: Settings
) -> SourceTestRead:
    runtime = await load_source_runtime(
        session, gcd_api_enabled=settings.metadata_gcd_api_v2_enabled
    )
    revision = next(item.policy.revision for item in runtime if item.policy.source is source)
    await session.rollback()
    checked_at = datetime.now(UTC)
    outcome = await MetadataSourceRegistry(
        runtime, gcd_api_enabled=settings.metadata_gcd_api_v2_enabled
    ).check(source, retry_authentication=True)
    recorded = await record_source_health(session, source, revision, outcome, checked_at)
    logger.info(
        "metadata_source_test_complete",
        source=source.value,
        status=outcome.status.value,
        recorded=recorded,
    )
    return SourceTestRead(outcome=outcome, recorded=recorded)
