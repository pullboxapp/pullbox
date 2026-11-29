"""Atomic GCD activation; validation runs before the application write transaction."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models.config import SystemConfig
from pullbox.providers.metadata.gcd_local_database import (
    GcdDatabaseError,
    GcdSnapshot,
    disk_read,
    signature,
    validate_candidate,
)
from pullbox.schemas.metadata_sources import GcdCatalogFileState, GcdCatalogHistory, GcdCatalogRead

ACTIVE_KEY = "metadata.gcd_local.active"
PREVIOUS_KEY = "metadata.gcd_local.previous"


async def validate_for_request(
    path: str | None, disconnected: Callable[[], Awaitable[bool]]
) -> GcdSnapshot:
    task = asyncio.create_task(validate_candidate(path))
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=0.25)
            if await disconnected():
                raise GcdDatabaseError("GCD validation cancelled. Saved settings are unchanged.")
            if done:
                return await task
    finally:
        if not task.done():
            task.cancel()
        with suppress(asyncio.CancelledError, GcdDatabaseError):
            await task


async def active_snapshot(session: AsyncSession) -> GcdSnapshot | None:
    row = await session.get(SystemConfig, ACTIVE_KEY, populate_existing=True)
    return GcdSnapshot.model_validate_json(row.value) if row else None


def _saved_snapshot(value: str | None) -> GcdSnapshot | None:
    if value is not None:
        with suppress(ValidationError):
            return GcdSnapshot.model_validate_json(value)
    return None


def _file_state(snapshot: GcdSnapshot) -> GcdCatalogFileState:
    try:
        return "matches" if signature(Path(snapshot.path)) == snapshot.signature else "changed"
    except FileNotFoundError:
        return "missing"
    except (GcdDatabaseError, OSError):
        return "unavailable"


async def _describe(snapshot: GcdSnapshot | None, enabled: bool) -> GcdCatalogRead | None:
    if snapshot is None:
        return None
    state: GcdCatalogFileState = "not_checked"
    if enabled:
        try:
            state = await disk_read(lambda _stop, _deadline: _file_state(snapshot))
        except GcdDatabaseError:
            state = "unavailable"
    return GcdCatalogRead(
        file_name=Path(snapshot.path).name,
        sha256=snapshot.sha256,
        size_bytes=snapshot.signature[2],
        validated_at=snapshot.validated_at,
        modified_at=datetime.fromtimestamp(snapshot.signature[3] // 1_000_000_000, UTC),
        file_state=state,
    )


async def catalog_history(session: AsyncSession, *, enabled: bool) -> GcdCatalogHistory:
    result = await session.execute(
        select(SystemConfig.key, SystemConfig.value).where(
            SystemConfig.key.in_((ACTIVE_KEY, PREVIOUS_KEY))
        )
    )
    rows = dict(result.tuples().all())
    current = _saved_snapshot(rows.get(ACTIVE_KEY))
    previous = _saved_snapshot(rows.get(PREVIOUS_KEY))
    await session.rollback()
    if current and previous and current.path == previous.path:
        previous = None  # Legacy revalidations could record the current file twice.
    return GcdCatalogHistory(
        current=await _describe(current, enabled), previous=await _describe(previous, enabled)
    )


async def activate_snapshot(session: AsyncSession, candidate: GcdSnapshot) -> None:
    """Caller owns the policy revision lock and commits both records together."""
    current = await session.get(SystemConfig, ACTIVE_KEY, populate_existing=True)
    old = _saved_snapshot(current.value) if current is not None else None
    # Revalidation updates the evidence, but cannot restore old bytes at the same path.
    if old is not None and old.path != candidate.path:
        previous = await session.get(SystemConfig, PREVIOUS_KEY, populate_existing=True)
        if previous is None:
            previous = SystemConfig(
                key=PREVIOUS_KEY, value=old.model_dump_json(), value_type="string"
            )
            session.add(previous)
        else:
            previous.value = old.model_dump_json()
    if current is None:
        current = SystemConfig(key=ACTIVE_KEY, value="", value_type="string")
        session.add(current)
    current.value = candidate.model_dump_json()
    await session.flush()
