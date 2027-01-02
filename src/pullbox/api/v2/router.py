"""Public integration routes. Browser actions are registered separately."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response
from fastapi.routing import iter_route_contexts
from pydantic import BaseModel

from pullbox.api.deps import DbSession
from pullbox.api.v2.access import Require
from pullbox.api.v2.catalog import read
from pullbox.api.v2.catalog import router as catalog_router
from pullbox.api.v2.contracts import ERRORS, PREFIX
from pullbox.api.v2.overviews import router as overviews_router
from pullbox.api.v2.reading import router as reading_router
from pullbox.api.v2.system import router as system_router
from pullbox.core.api_keys import PUBLIC_SCOPES, ApiScope, PublicScope
from pullbox.schemas.library import LibraryStats
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.library_service import LibraryService

authenticated = Require()


class Capabilities(BaseModel):
    version: Literal["v2"] = "v2"
    scopes: tuple[PublicScope, ...]
    operations: list[str]


def integration_contract(router: APIRouter) -> dict[str, frozenset[ApiScope]]:
    """Build capabilities at registration, rejecting undocumented permission rules."""
    grants: dict[str, frozenset[ApiScope]] = {}
    for route in iter_route_contexts(router.routes):
        if not route.include_in_schema:
            raise RuntimeError(f"Public route missing from documentation: {route.path}")
        rules = [dep.call for dep in route.dependant.dependencies if isinstance(dep.call, Require)]
        declared = (route.openapi_extra or {}).get("x-required-scopes")
        if not route.methods or len(rules) != 1 or declared != rules[0].schema["x-required-scopes"]:
            raise RuntimeError(f"Missing or inconsistent API v2 permissions: {route.path}")
        if not set(rules[0].scopes).issubset(PUBLIC_SCOPES):
            raise RuntimeError(f"Unsupported API permissions: {route.path}")
        for method in sorted(route.methods):
            grants[f"{method} {route.path}"] = frozenset(rules[0].scopes)
    return grants


def public_router(*, reader_enabled: bool) -> APIRouter:
    """Build the same contract for dispatch, documentation and key discovery."""
    router = APIRouter(prefix=PREFIX, tags=["Pullbox"], responses=ERRORS)

    @router.get("/capabilities", openapi_extra=authenticated.schema)
    async def capabilities(
        principal: Annotated[ApiPrincipal, Depends(authenticated)], response: Response
    ) -> Capabilities:
        response.headers["Cache-Control"] = "no-store"
        operations = [
            operation
            for operation, required in integrations.items()
            if required.issubset(principal.scopes)
        ]
        return Capabilities(scopes=principal.scopes, operations=operations)

    @router.get("/library/stats", openapi_extra=read.schema)
    async def library_stats(
        _principal: Annotated[ApiPrincipal, Depends(read)], session: DbSession
    ) -> LibraryStats:
        return await LibraryService.overview(session)

    router.include_router(catalog_router)
    router.include_router(overviews_router)
    router.include_router(system_router)
    if reader_enabled:
        router.include_router(reading_router)
    integrations = integration_contract(router)
    return router
