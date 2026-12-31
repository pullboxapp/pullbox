"""Atomic GCD activation; validation runs before the application write transaction."""

import asyncio
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import MetadataSource
from pullbox.models.config import SystemConfig
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.providers.metadata.gcd_local_database import (
    GcdDatabaseError,
    GcdSnapshot,
    matching_signature,
    mounted_read,
    validate_candidate,
)
from pullbox.schemas.metadata_sources import (
    GcdCatalogFileState,
    GcdCatalogHistory,
    GcdCatalogRead,
    GcdCatalogRestore,
    SourcePolicyRead,
    SourcePolicyWrite,
    SourceSettings,
)
from pullbox.services.metadata_discovery import MetadataSourceError
from pullbox.services.metadata_sources import (
    SourceConfigurationConflictError,
    read_source_policies,
    save_source_policy,
)

ACTIVE_KEY = "metadata.gcd_local.active"
PREVIOUS_KEY = "metadata.gcd_local.previous"


async def validate_for_request(path: str | None, disconnect: asyncio.Future[None]) -> GcdSnapshot:
    task = asyncio.create_task(validate_candidate(path))
    try:
        await asyncio.wait((task, disconnect), return_when=asyncio.FIRST_COMPLETED)
        if disconnect.done():
            raise GcdDatabaseError("GCD validation cancelled. Saved settings are unchanged.")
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
        return "matches" if matching_signature(snapshot) is not None else "changed"
    except FileNotFoundError:
        return "missing"
    except (GcdDatabaseError, OSError):
        return "unavailable"


async def _mounted_state(
    snapshot: GcdSnapshot, *, allow_validation: bool = True
) -> GcdCatalogFileState:
    try:
        return await mounted_read(
            lambda _stop, _deadline: _file_state(snapshot), allow_validation=allow_validation
        )
    except GcdDatabaseError:
        return "unavailable"


async def _bounded_mounted_state(
    snapshot: GcdSnapshot, *, allow_validation: bool = True
) -> GcdCatalogFileState:
    check = asyncio.create_task(_mounted_state(snapshot, allow_validation=allow_validation))
    done, _ = await asyncio.wait({check}, timeout=1)
    return check.result() if done else "unavailable"


async def mounted_catalog_checksum(session: AsyncSession) -> str | None:
    """Use the validated digest only while the same file is still mounted."""
    row = await session.get(SystemConfig, ACTIVE_KEY, populate_existing=True)
    snapshot = _saved_snapshot(row.value) if row else None
    if snapshot and await _bounded_mounted_state(snapshot) == "matches":
        return snapshot.sha256
    return None


async def _describe(snapshot: GcdSnapshot | None, enabled: bool) -> GcdCatalogRead | None:
    if snapshot is None:
        return None
    return GcdCatalogRead(
        file_name=Path(snapshot.path).name,
        sha256=snapshot.sha256,
        size_bytes=snapshot.signature[2],
        validated_at=snapshot.validated_at,
        modified_at=datetime.fromtimestamp(snapshot.signature[3] // 1_000_000_000, UTC),
        file_state=await _mounted_state(snapshot) if enabled else "not_checked",
    )


async def _snapshots(session: AsyncSession) -> tuple[GcdSnapshot | None, GcdSnapshot | None]:
    result = await session.execute(
        select(SystemConfig.key, SystemConfig.value).where(
            SystemConfig.key.in_((ACTIVE_KEY, PREVIOUS_KEY))
        )
    )
    rows = dict(result.tuples().all())
    current = _saved_snapshot(rows.get(ACTIVE_KEY))
    previous = _saved_snapshot(rows.get(PREVIOUS_KEY))
    if current and previous and current.path == previous.path:
        previous = None  # Legacy revalidations could record the current file twice.
    return current, previous


async def _local_policy(session: AsyncSession) -> SourcePolicyRead:
    return next(
        p for p in await read_source_policies(session) if p.source is MetadataSource.GCD_LOCAL
    )


async def keep_usable_previous(session: AsyncSession, candidate: GcdSnapshot) -> bool:
    """Check before the policy write lock; the caller's revision guard covers both records."""
    current, previous = await _snapshots(session)
    await session.rollback()
    if not current or not previous or candidate.path in (current.path, previous.path):
        return False
    return (
        await _bounded_mounted_state(current) != "matches"
        and await _bounded_mounted_state(previous) == "matches"
    )


async def catalog_history(session: AsyncSession) -> GcdCatalogHistory:
    policy = await _local_policy(session)
    current, previous = await _snapshots(session)
    await session.rollback()
    return GcdCatalogHistory(
        revision=policy.revision,
        current=await _describe(current, policy.enabled),
        previous=await _describe(previous, policy.enabled),
    )


async def restore_previous_catalog(
    session: AsyncSession, selection: GcdCatalogRestore
) -> SourcePolicyRead:
    policy = await _local_policy(session)
    current, previous = await _snapshots(session)
    await session.rollback()
    if (
        not policy.enabled
        or policy.revision != selection.revision
        or current is None
        or current.path != policy.settings.database_path
        or previous is None
        or previous.sha256 != selection.previous_sha256
    ):
        raise SourceConfigurationConflictError(
            "Catalog selection changed or is no longer available. "
            "Load saved GCD settings before restoring."
        )

    unavailable = (
        "The previous catalog could not be verified. Check its mount and permissions, "
        "then load saved GCD settings. The active catalog was not changed."
    )
    try:
        await GcdLocalSource(previous).check()
    except MetadataSourceError as exc:
        raise SourceConfigurationConflictError(unavailable) from exc

    result = await save_source_policy(
        session,
        MetadataSource.GCD_LOCAL,
        SourcePolicyWrite(
            revision=policy.revision,
            enabled=True,
            priority=policy.priority,
            domain_priorities=policy.domain_priorities,
            settings=SourceSettings(database_path=previous.path),
        ),
    )
    # A file can change while waiting for the policy lock. Check only its attributes
    # here and never hold the writer waiting indefinitely for a stalled mount.
    if await _bounded_mounted_state(previous, allow_validation=False) != "matches":
        raise SourceConfigurationConflictError(unavailable)
    await activate_snapshot(session, previous)
    return result


async def activate_validated_candidate(
    session: AsyncSession,
    candidate: GcdSnapshot,
    *,
    keep_previous: bool,
    disconnect: asyncio.Future[None],
) -> None:
    """Recheck after the settings lock; the caller rolls back the policy on failure."""
    if await _bounded_mounted_state(candidate, allow_validation=False) != "matches":
        raise GcdDatabaseError(
            "The candidate file changed or could not be checked. "
            "Check its mount and permissions. Validate the candidate again. "
            "Saved settings are unchanged."
        )
    if disconnect.done():
        raise GcdDatabaseError("GCD validation cancelled. Saved settings are unchanged.")
    await activate_snapshot(session, candidate, keep_previous=keep_previous)


async def activate_snapshot(
    session: AsyncSession, candidate: GcdSnapshot, *, keep_previous: bool = False
) -> None:
    """Caller owns the policy revision lock and commits both records together."""
    current = await session.get(SystemConfig, ACTIVE_KEY, populate_existing=True)
    old = _saved_snapshot(current.value) if current is not None else None
    # Revalidation updates the evidence, but cannot restore old bytes at the same path.
    if old is not None and old.path != candidate.path and not keep_previous:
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
