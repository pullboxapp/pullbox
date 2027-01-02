"""Small first slice of v2. Only advertise implemented operations."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response
from fastapi.routing import iter_route_contexts
from pydantic import BaseModel

from pullbox.api.deps import DbSession, InteractiveOperatorUser
from pullbox.api.key_management import issue_key
from pullbox.api.v2.access import Require
from pullbox.api.v2.acquisition import router as acquisition_router
from pullbox.api.v2.acquisition_reads import router as acquisition_reads_router
from pullbox.api.v2.activity import router as activity_router
from pullbox.api.v2.additions import router as additions_router
from pullbox.api.v2.blocklist import router as blocklist_router
from pullbox.api.v2.catalog import router as catalog_router
from pullbox.api.v2.catalog_edits import router as edits_router
from pullbox.api.v2.contracts import ERRORS, PREFIX
from pullbox.api.v2.import_reads import router as import_reads_router
from pullbox.api.v2.import_scans import router as import_scans_router
from pullbox.api.v2.imports import router as import_router
from pullbox.api.v2.library import router as library_router
from pullbox.api.v2.metadata_editor import router as editor_router
from pullbox.api.v2.metadata_workflows import router as workflows_router
from pullbox.api.v2.monitoring import router as monitoring_router
from pullbox.api.v2.overviews import router as overviews_router
from pullbox.api.v2.post_processing import router as processing_router
from pullbox.api.v2.post_processing_reads import router as processing_reads_router
from pullbox.api.v2.provider_discovery import router as discovery_router
from pullbox.api.v2.provider_links import router as links_router
from pullbox.api.v2.reading import router as reading_router
from pullbox.api.v2.relationships import router as relationships_router
from pullbox.api.v2.system import router as system_router
from pullbox.api.v2.transfers import router as transfers_router
from pullbox.core.api_keys import ApiScope
from pullbox.schemas.auth import APIKeyCreatedResponse, ScopedKeyCreate
from pullbox.schemas.library import LibraryStats
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.library_service import LibraryService

v2_router = APIRouter(prefix=PREFIX, tags=["v2"], responses=ERRORS)
authenticated = Require()
read = Require(ApiScope.READ)


class Capabilities(BaseModel):
    version: Literal["v2"] = "v2"
    scopes: tuple[ApiScope, ...]
    operations: list[str]


@v2_router.get("/capabilities", openapi_extra=authenticated.schema)
async def capabilities(
    principal: Annotated[ApiPrincipal, Depends(authenticated)], response: Response
) -> Capabilities:
    """Return this key's permissions and available integration operations."""
    response.headers["Cache-Control"] = "no-store"
    operations = [
        operation
        for operation, required in INTEGRATIONS.items()
        if required.issubset(principal.scopes)
    ]
    return Capabilities(scopes=principal.scopes, operations=operations)


@v2_router.get("/library/stats", openapi_extra=read.schema)
async def library_stats(
    _principal: Annotated[ApiPrincipal, Depends(read)], session: DbSession
) -> LibraryStats:
    """Read library counts and size without starting a scan or provider request."""
    return await LibraryService.overview(session)


@v2_router.post("/auth/apikeys", status_code=201, include_in_schema=False)
async def create_scoped_key(
    request: Request,
    response: Response,
    body: ScopedKeyCreate,
    user: InteractiveOperatorUser,
    session: DbSession,
) -> APIKeyCreatedResponse:
    """Only the interactive registry can issue credentials, even for admin scopes."""
    response.headers["Cache-Control"] = "no-store"
    return await issue_key(request, body, user, session)


def integration_contract(router: APIRouter) -> dict[str, frozenset[ApiScope]]:
    """Build capabilities at registration, rejecting undocumented permission rules."""
    grants: dict[str, frozenset[ApiScope]] = {}
    for route in iter_route_contexts(router.routes):
        if not route.include_in_schema:
            continue
        rules = [dep.call for dep in route.dependant.dependencies if isinstance(dep.call, Require)]
        declared = (route.openapi_extra or {}).get("x-required-scopes")
        if not route.methods or len(rules) != 1 or declared != rules[0].schema["x-required-scopes"]:
            raise RuntimeError(f"Missing or inconsistent API v2 permissions: {route.path}")
        for method in sorted(route.methods):
            grants[f"{method} {route.path}"] = frozenset(rules[0].scopes)
    return grants


v2_router.include_router(catalog_router)
v2_router.include_router(edits_router)
v2_router.include_router(relationships_router)
v2_router.include_router(editor_router)
v2_router.include_router(workflows_router)
v2_router.include_router(discovery_router)
v2_router.include_router(links_router)
v2_router.include_router(additions_router)
v2_router.include_router(acquisition_reads_router)
v2_router.include_router(acquisition_router)
v2_router.include_router(transfers_router)
v2_router.include_router(blocklist_router)
v2_router.include_router(processing_reads_router)
v2_router.include_router(processing_router)
v2_router.include_router(import_scans_router)
v2_router.include_router(import_reads_router)
v2_router.include_router(import_router)
v2_router.include_router(library_router)
v2_router.include_router(activity_router)
v2_router.include_router(system_router)
v2_router.include_router(reading_router)
v2_router.include_router(overviews_router)
v2_router.include_router(monitoring_router)
INTEGRATIONS = integration_contract(v2_router)
