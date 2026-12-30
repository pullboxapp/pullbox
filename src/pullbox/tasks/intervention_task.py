"""Intervention queue maintenance task.

Only ordinary suggestions age out. Recovery and held downloads stay pending.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from pullbox.core.scheduler import scheduled_task
from pullbox.database import get_session_factory
from pullbox.services.intervention_retention import review_days
from pullbox.services.intervention_service import InterventionService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger(__name__)


async def _run_expiry(session: AsyncSession) -> int:
    """Run expiry logic against the given session. Returns count expired."""
    return await InterventionService().expire_stale(session, await review_days(session))


@scheduled_task(
    task_id="expire_pending_matches",
    trigger="cron",
    display_name="Expire Pending Matches",
    hour=6,
)
async def expire_pending_matches() -> None:
    """Expire stale pending matches past the configured threshold."""
    factory = get_session_factory()

    async with factory() as session:
        try:
            count = await _run_expiry(session)
            await session.commit()
            if count:
                logger.info("expire_pending_matches_complete", expired=count)
        except Exception:
            await session.rollback()
            raise
