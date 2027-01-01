"""Provider links and explicit, single-source searches for an existing record."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from pullbox.api.deps import DbSession, Settings
from pullbox.api.v1 import locg_links as locg
from pullbox.api.v2.catalog import RecordId, read
from pullbox.api.v2.catalog_edits import write
from pullbox.core.exceptions import PullboxError, ValidationError
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models import Issue, Series, StoryArc
from pullbox.providers.metadata.locg import CatalogPreviewError, LocgPausedError
from pullbox.schemas.api_provider_links import ArcProviders, LocgMatchCard, ProviderSearch
from pullbox.schemas.issue_metadata_links import (
    IssueCandidatesQuery,
    IssueLinkCandidates,
    IssueLinksRead,
)
from pullbox.schemas.metadata_sources import (
    SeriesDiscoveryQuery,
    SeriesSearchResponse,
    SeriesSearchResult,
    StoryArcDiscoveryQuery,
    StoryArcDiscoveryRead,
)
from pullbox.schemas.series_metadata_links import (
    SeriesLinkIdentity,
    SeriesLinkSource,
    SeriesLinksRead,
)
from pullbox.services.api_catalog import require_record
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.issue_metadata_links import issue_link_candidates, read_issue_links
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_provider_pages import PageKind, provider_page, result_page
from pullbox.services.metadata_read_cache import source_read_cache
from pullbox.services.metadata_source_notices import source_access_detail
from pullbox.services.metadata_sources import load_source_runtime
from pullbox.services.series_metadata_links import SOURCE_LABELS, read_series_links
from pullbox.services.story_arc_linked_sources import arc_identities
from pullbox.services.story_arc_manual_link import link_sources
from pullbox.services.story_arc_service import StoryArcServiceError

router = APIRouter()
Reader = Annotated[ApiPrincipal, Depends(read)]
Editor = Annotated[ApiPrincipal, Depends(write)]


@contextmanager
def review_errors() -> Iterator[None]:
    try:
        yield
    except LocgPausedError as exc:
        raise PullboxError(
            "LOCG is paused. Check Metadata settings.", "PROVIDER_PAUSED", 429
        ) from exc
    except (
        ValueError,
        ValidationError,
        CatalogPreviewError,
        StoryArcServiceError,
        IntegrityError,
    ) as exc:
        raise PullboxError(
            "Check the provider, parent and edition. Reload the links and preview again.",
            "PROVIDER_LINK_CONFLICT",
            409,
        ) from exc


@router.get("/series/{series_id}/provider-links", openapi_extra=read.schema)
async def series_links(
    request: Request, session: DbSession, settings: Settings, series_id: RecordId, key: Reader
) -> SeriesLinksRead:
    await require_record(session, Series, series_id)
    with review_errors():
        return await read_series_links(
            session,
            series_id,
            gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
            locg_enabled=locg.get_discovery(request) is not None,
            include_page_urls=True,
        )


@router.get("/issues/{issue_id}/provider-links", openapi_extra=read.schema)
async def issue_links(
    request: Request, session: DbSession, settings: Settings, issue_id: RecordId, key: Reader
) -> IssueLinksRead:
    await require_record(session, Issue, issue_id)
    with review_errors():
        return await read_issue_links(
            session,
            issue_id,
            gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
            locg_enabled=locg.get_discovery(request) is not None,
            include_page_urls=True,
        )


@router.get("/story-arcs/{arc_id}/provider-links", openapi_extra=read.schema)
async def arc_links(session: DbSession, arc_id: RecordId, key: Reader) -> ArcProviders:
    arc = await require_record(session, StoryArc, arc_id)
    with review_errors():
        links = await arc_identities(session, arc)
        return ArcProviders(
            title=arc.name,
            identities=[
                SeriesLinkIdentity(
                    namespace=IdentityNamespace(ns),
                    external_id=value.external_id,
                    state=value.state,
                    page_url=await provider_page(
                        session, "story_arc", ns, value.external_id, value.state, value.source_url
                    ),
                )
                for ns, value in links.items()
                if value.state is not None
            ],
            sources=[
                SeriesLinkSource(source=p.source, label=SOURCE_LABELS[p.source])
                for p in await link_sources(session, arc)
            ],
        )


async def _registry(session: DbSession, settings: Settings) -> MetadataSourceRegistry:
    gcd = settings.metadata_gcd_api_v2_enabled
    runtime = await load_source_runtime(session, gcd_api_enabled=gcd)
    await session.rollback()
    return MetadataSourceRegistry(
        runtime, gcd_api_enabled=gcd, read_cache=source_read_cache(session)
    )


def _public_page(
    kind: PageKind, namespace: IdentityNamespace, external_id: str, address: str | None
) -> str | None:
    # The browser's fallback redirect requires a v1 browser session.
    url = result_page(kind, namespace, external_id, address)
    return url if url and url.startswith("https://") else None


@router.post("/series/{series_id}/provider-links/search", openapi_extra=write.schema)
async def search_series(
    request: Request,
    session: DbSession,
    settings: Settings,
    series_id: RecordId,
    key: Editor,
    body: ProviderSearch,
) -> SeriesSearchResponse:
    with review_errors():
        links = await series_links(request, session, settings, series_id, key)
        if not any(option.source == body.source for option in links.sources):
            raise ValueError("Source unavailable.")
        registry = await _registry(session, settings)
        snapshot = await registry.discover(
            SeriesDiscoveryQuery(
                query=body.query,
                sources=[body.source],
                search_mode="full",
                offsets={body.source: (body.page - 1) * 20},
                limit_per_source=20,
            )
        )
        rows = [
            SeriesSearchResult.model_validate(row, from_attributes=True) for row in snapshot.results
        ]
        for row in rows:
            row.page_url = _public_page(
                "series", row.identity_namespace, row.external_id, row.resource_url
            )
        await write(session, request.headers.get("X-API-Key"))
        return SeriesSearchResponse(
            results=rows,
            sources=snapshot.sources,
            access_notices={
                outcome.source: f"{SOURCE_LABELS[outcome.source]}: {detail}."
                for outcome in snapshot.sources
                if (detail := source_access_detail(outcome))
            },
        )


@router.post("/story-arcs/{arc_id}/provider-links/search", openapi_extra=write.schema)
async def search_arcs(
    request: Request,
    session: DbSession,
    settings: Settings,
    arc_id: RecordId,
    key: Editor,
    body: ProviderSearch,
) -> StoryArcDiscoveryRead:
    arc = await require_record(session, StoryArc, arc_id)
    with review_errors():
        if not any(option.source == body.source for option in await link_sources(session, arc)):
            raise ValueError("Source unavailable.")
        registry = await _registry(session, settings)
        result = await registry.discover_arcs(
            StoryArcDiscoveryQuery(
                query=body.query,
                sources=[body.source],
                pages={body.source: body.page},
            )
        )
        await write(session, request.headers.get("X-API-Key"))
        return result


@router.post("/issues/{issue_id}/provider-links/candidates", openapi_extra=write.schema)
async def candidate_issues(
    request: Request,
    session: DbSession,
    settings: Settings,
    issue_id: RecordId,
    key: Editor,
    body: IssueCandidatesQuery,
) -> IssueLinkCandidates:
    await require_record(session, Issue, issue_id)
    with review_errors():
        result = await issue_link_candidates(
            session, issue_id, body, gcd_api_enabled=settings.metadata_gcd_api_v2_enabled
        )
        if result.data:
            for row in result.data.results:
                row.page_url = _public_page(
                    "issue", row.identity_namespace, row.external_id, row.resource_url
                )
        await write(session, request.headers.get("X-API-Key"))
        return result


class LocgCards(BaseModel):
    results: list[LocgMatchCard]
    more_ticket: str
    notice: str | None
    outcome: dict[str, str | int | None]


class LocgProgress(BaseModel):
    parent_id: str
    checked: int
    total: int | None
    next_page: int
    wait_seconds: int


class LocgCandidates(BaseModel):
    results: list[LocgMatchCard] = Field(default_factory=list)
    next_page: int | None = None
    catalog_progress: LocgProgress | None = None


class LocgDetails(BaseModel):
    release_date: str | None = None
    price: str | None = None
    page_count: int | None = None


@router.post("/series/{series_id}/provider-links/locg/search", openapi_extra=write.schema)
async def search_locg(
    request: Request, session: DbSession, series_id: RecordId, body: locg.Search, key: Editor
) -> LocgCards:
    await require_record(session, Series, series_id)
    with review_errors():
        cards = await locg.search_cards(locg.discovery(request), series_id, body, session)
        await write(session, request.headers.get("X-API-Key"))
        return LocgCards.model_validate(cards)


@router.post("/issues/{issue_id}/provider-links/locg/candidates", openapi_extra=write.schema)
async def browse_locg(
    request: Request, session: DbSession, issue_id: RecordId, body: locg.Browse, key: Editor
) -> LocgCandidates:
    await require_record(session, Issue, issue_id)
    with review_errors():
        cards = await locg.candidate_cards(
            locg.discovery(request), issue_id, body, session, stepwise=True
        )
        await write(session, request.headers.get("X-API-Key"))
        return LocgCandidates.model_validate(cards)


@router.post("/issues/{issue_id}/provider-links/locg/details", openapi_extra=write.schema)
async def details_locg(
    request: Request, session: DbSession, issue_id: RecordId, body: locg.DetailRequest, key: Editor
) -> LocgDetails:
    await require_record(session, Issue, issue_id)
    with review_errors():
        details = await locg.candidate_details(locg.discovery(request), issue_id, body, session)
        await write(session, request.headers.get("X-API-Key"))
        return LocgDetails.model_validate(details)
