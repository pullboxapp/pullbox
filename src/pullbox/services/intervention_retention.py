"""Retention settings shared by daily cleanup and its operator-facing dates."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pullbox.core.config_resolver import get_int_setting, load_system_config_values

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

DEFAULT_REVIEW_DAYS = 10


async def review_days(session: AsyncSession) -> int:
    key = "search_intervention_expiry_days"
    return get_int_setting(
        await load_system_config_values(session, (key,)), key, DEFAULT_REVIEW_DAYS
    )


async def failure_block_days(session: AsyncSession) -> int:
    key = "blocklist.expiry_days"
    return get_int_setting(await load_system_config_values(session, (key,)), key, 90)
