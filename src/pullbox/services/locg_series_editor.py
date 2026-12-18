"""Explicit LOCG choices for a verified series, independent of scheduled refresh."""

from datetime import UTC, datetime, timedelta

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models.metadata_identity import SeriesExternalIdentity as Link
from pullbox.providers.metadata.locg import (
    CATALOG_TTL,
    CatalogPreviewError,
    LocgDeniedError,
    LocgDiscovery,
    LocgPausedError,
    LocgProxyError,
    SeriesHit,
)
from pullbox.schemas.metadata_sources import LocgComparisonSource, SourceStatus
from pullbox.services.editor_observations import store_series
from pullbox.services.locg_addresses import remember_series_address
from pullbox.services.series_metadata_editor import _display, _validated


class SeriesFacts(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    series_id: int
    revision: int
    hit: SeriesHit


async def remember_selection(session: AsyncSession, series_id: int, hit: SeriesHit) -> None:
    """Retain only the selected series facts, not the query, artwork or catalog."""
    link = (
        await session.execute(
            select(Link.id, Link.revision).where(
                Link.series_id == series_id,
                Link.identity_namespace == IdentityNamespace.LOCG,
                Link.external_id == str(hit.id),
                Link.verification_state == IdentityVerificationState.VERIFIED,
            )
        )
    ).one()
    facts = SeriesFacts(series_id=series_id, revision=link.revision, hit=hit)
    await remember_series_address(session, series_id, hit)
    await store_series(
        session, link.id, str(hit.id), facts.model_dump(mode="json"), datetime.now(UTC)
    )


def _choices(hit: SeriesHit) -> dict[str, str]:
    values = {}
    for field, value in (
        ("title", hit.title),
        ("publisher", hit.publisher),
        ("year_start", hit.year),
    ):
        if value is not None:
            try:
                values[field] = _display(_validated(field, value))
            except ValueError:
                continue
    return values


async def compare(
    reader: LocgDiscovery,
    series_id: int,
    title: str,
    external_id: str,
    revision: int,
    saved: tuple[str, dict[str, object], datetime] | None,
    *,
    remote: bool,
) -> tuple[LocgComparisonSource, SeriesFacts | None]:
    row = LocgComparisonSource(label="LOCG", status=SourceStatus.NOT_QUERIED)
    now = reader.store.now() if reader.store else datetime.now(UTC)
    if saved and saved[0] == external_id and saved[2] <= now:
        try:
            old = SeriesFacts.model_validate(saved[1])
        except ValueError:
            old = None
        if (
            old
            and old.series_id == series_id
            and old.revision == revision
            and str(old.hit.id) == external_id
        ):
            title = old.hit.title
            row.values = _choices(old.hit)
            row.status = SourceStatus.OK
            row.checked_at = saved[2]
    if not remote and saved:
        return row, None
    if row.checked_at and timedelta(0) <= now - row.checked_at < CATALOG_TTL:
        if reader.store:
            await reader.store.hit()
        row.notice = "Using cached series details."
        return row, None
    try:
        match = await reader.editor_series(
            title,
            external_id,
            remote=remote,
            revalidate=saved is not None and row.checked_at is None,
        )
    except LocgPausedError as exc:
        row.status, row.notice = SourceStatus.RATE_LIMITED, str(exc)
    except (LocgDeniedError, LocgProxyError) as exc:
        row.status, row.notice = SourceStatus.UNAVAILABLE, str(exc)
    except CatalogPreviewError as exc:
        row.status, row.notice = SourceStatus.INCOMPATIBLE_RESPONSE, str(exc)
    except (OSError, ValueError, RuntimeError):
        row.status = SourceStatus.UNAVAILABLE
        row.notice = "LOCG series details are unavailable. Try again later."
    else:
        if match is None:
            if not remote:
                return row, None
            row.status = SourceStatus.NOT_FOUND
            row.notice = (
                "The search did not return the linked LOCG series ID. Check the series link."
            )
        else:
            row.checked_at, hit = match
            row.values, row.status = _choices(hit), SourceStatus.OK
            fresh = SeriesFacts(series_id=series_id, revision=revision, hit=hit) if remote else None
            return row, fresh
    if row.checked_at:
        row.notice = f"{row.notice} Showing the last successful comparison."
    return row, None
