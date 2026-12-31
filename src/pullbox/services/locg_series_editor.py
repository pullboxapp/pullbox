"""Link-bound LOCG series comparisons for the editor and reconciliation."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.publication import publication_choices
from pullbox.models.metadata_identity import SeriesExternalIdentity as Link
from pullbox.models.metadata_identity import SeriesProviderObservation as Observation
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
from pullbox.services.publication_classification import record_locg_series
from pullbox.services.series_metadata_editor import _display, _validated


class SeriesFacts(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    series_id: int
    revision: int
    hit: SeriesHit


@dataclass(frozen=True)
class ProfileContext:
    slug: str | None = None
    cached: tuple[datetime, SeriesHit] | None = None
    expired: bool = False


def saved_profile(
    slug: str | None, checked: datetime, hit: SeriesHit, now: datetime
) -> ProfileContext:
    """An expired comparison isn't missing, but must not supply new values."""
    if checked > now or not hit.overview:
        return ProfileContext(slug)
    if now - checked >= CATALOG_TTL:
        return ProfileContext(slug, expired=True)
    return ProfileContext(slug, (checked, hit))


def retained_comparison(
    payload: dict[str, object], series_id: int, external_id: str, revision: int
) -> tuple[SeriesHit | None, Literal["invalid", "changed", "conflict"] | None]:
    try:
        facts = SeriesFacts.model_validate(payload)
    except ValueError:
        return None, "invalid"
    if facts.revision != revision:
        return None, "changed"
    if facts.series_id != series_id or str(facts.hit.id) != external_id:
        return None, "conflict"
    return facts.hit, None


def _verified(
    payload: dict[str, object], series_id: int, external_id: str, revision: int
) -> SeriesHit | None:
    return retained_comparison(payload, series_id, external_id, revision)[0]


async def profile_context(
    session: AsyncSession, series_id: int, external_id: str, now: datetime
) -> ProfileContext:
    row = (
        await session.execute(
            select(Link.resource_url, Link.revision, Observation)
            .outerjoin(Observation, Observation.identity_id == Link.id)
            .where(
                Link.series_id == series_id,
                Link.identity_namespace == IdentityNamespace.LOCG,
                Link.external_id == external_id,
                Link.verification_state == IdentityVerificationState.VERIFIED,
            )
        )
    ).one_or_none()
    if not row:
        return ProfileContext()
    url, revision, saved = row
    return series_context(series_id, external_id, url, revision, saved, now)


def series_context(
    series_id: int,
    external_id: str,
    url: str | None,
    revision: int,
    saved: Observation | None,
    now: datetime,
) -> ProfileContext:
    match = re.fullmatch(
        rf"https://leagueofcomicgeeks\.com/comics/series/{re.escape(external_id)}/([A-Za-z0-9][A-Za-z0-9_-]{{0,199}})/?",
        url or "",
    )
    slug = match[1] if match else None
    if saved and saved.external_id == external_id:
        hit = _verified(saved.values_json, series_id, external_id, revision)
        if hit:
            return saved_profile(slug, saved.checked_at, hit, now)
    return ProfileContext(slug)


async def remember_selection(
    session: AsyncSession, series_id: int, hit: SeriesHit, *, checked_at: datetime | None = None
) -> None:
    """Retain only the selected series facts, not the query, artwork or catalog."""
    link = (
        await session.scalars(
            select(Link).where(
                Link.series_id == series_id,
                Link.identity_namespace == IdentityNamespace.LOCG,
                Link.external_id == str(hit.id),
                Link.verification_state == IdentityVerificationState.VERIFIED,
            )
        )
    ).one()
    await remember_series_address(session, series_id, hit)
    if not hit.overview:
        previous = await session.scalar(
            select(Observation).where(Observation.identity_id == link.id)
        )
        if previous and previous.external_id == link.external_id:
            old = _verified(previous.values_json, series_id, link.external_id, link.revision)
            if old and old.overview:
                return
    facts = SeriesFacts(series_id=series_id, revision=link.revision, hit=hit)
    await record_locg_series(session, link, hit)
    await store_series(
        session,
        link.id,
        str(hit.id),
        facts.model_dump(mode="json"),
        checked_at or datetime.now(UTC),
    )


def profile_values(hit: SeriesHit) -> dict[str, object]:
    fields: dict[str, object] = {
        "title": hit.title,
        "publisher": hit.publisher,
        "year_start": hit.year,
    }
    if hit.overview:
        fields.update(hit.overview.model_dump(exclude_none=True))
    values = {}
    for field, value in fields.items():
        if value is not None:
            try:
                values[field] = _validated(field, value)
            except ValueError:
                continue
    return values


def choices(hit: SeriesHit) -> dict[str, str]:
    values = {field: _display(value) for field, value in profile_values(hit).items()}
    values.update(
        publication_choices(
            title=hit.title, binding=values.get("binding"), publishing=values.get("archive_format")
        )
    )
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
    slug: str | None = None,
) -> tuple[LocgComparisonSource, SeriesFacts | None]:
    row = LocgComparisonSource(label="LOCG", status=SourceStatus.NOT_QUERIED)
    now = reader.store.now() if reader.store else datetime.now(UTC)
    old = None
    if saved and saved[0] == external_id and saved[2] <= now:
        old = _verified(saved[1], series_id, external_id, revision)
        if old:
            title = old.title
            row.values = choices(old)
            row.status = SourceStatus.OK
            row.checked_at = saved[2]
    if not remote and saved:
        return row, None
    if (
        row.checked_at
        and (not slug or (old and old.overview))
        and timedelta(0) <= now - row.checked_at < CATALOG_TTL
    ):
        if reader.store:
            await reader.store.hit()
        row.notice = "Using cached series details."
        return row, None
    try:
        match = await reader.editor_series(
            title,
            external_id,
            remote=remote,
            slug=slug,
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
                "LOCG could not verify the linked series page. Check the series link."
                if slug
                else "The search did not return the linked LOCG series ID. Check the series link."
            )
        else:
            if old and old.overview and not match[1].overview:
                row.notice = "Showing the last complete LOCG Overview."
                return row, None
            row.checked_at, hit = match
            row.values, row.status = choices(hit), SourceStatus.OK
            fresh = SeriesFacts(series_id=series_id, revision=revision, hit=hit) if remote else None
            return row, fresh
    if row.checked_at:
        row.notice = f"{row.notice} Showing the last successful comparison."
    return row, None
