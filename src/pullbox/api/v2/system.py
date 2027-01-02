"""Read-only health summary for scoped integrations."""

from fastapi import APIRouter, Depends, Response

from pullbox.api.deps import DbSession
from pullbox.api.v2.access import Require
from pullbox.core.api_keys import ApiScope
from pullbox.schemas.api_system import (
    HealthOverview,
)
from pullbox.services import api_health as health


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


read = Require(ApiScope.HEALTH)
router = APIRouter(dependencies=[Depends(read), Depends(_no_store)])


@router.get("/health", openapi_extra=read.schema)
async def health_overview(session: DbSession) -> HealthOverview:
    return await health.overview(session)
