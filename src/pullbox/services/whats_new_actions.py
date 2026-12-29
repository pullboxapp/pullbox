"""Explicit, cache-bound discovery links; no LOCG provider, fuzzy match or writes to files."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, date
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import or_, select

from pullbox.core.metadata_identity import (
    ExactIdentityEvidence,
    ExternalIdentityRef,
    IdentityEvidenceKind,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.metadata_identity_events import (
    IdentityEventActor,
    IdentityEventEvidence,
    IdentityEventRequest,
    IdentityEvidenceLocator,
    IdentityEvidenceRecordKind,
)
from pullbox.core.metadata_identity_state import (
    IdentityVerificationAction,
    IdentityVerificationState,
)
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.series import Series
from pullbox.models.whats_new import WhatsNewReleaseCache
from pullbox.schemas.whats_new import WhatsNewSeriesSelection
from pullbox.services.metadata_identity_review import (
    confirm_locg_series_selection,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.schemas.whats_new import WhatsNewExistingLink


class WhatsNewSelectionError(ValueError):
    """The saved release cannot authorize this selection."""


_LOCG_EDITION_URL = re.compile(
    r"https://leagueofcomicgeeks\.com/comic/([1-9][0-9]*)/[a-z0-9]+(?:-[a-z0-9]+)*"
    r"(?:\?variant=([1-9][0-9]*))?"
)


def release_base_id(url: object, release_id: object) -> str | None:
    """Validate both parts of an edition link. A variant ID is not an issue ID."""
    if not isinstance(url, str) or len(url) > 2048:
        return None
    match = _LOCG_EDITION_URL.fullmatch(url)
    if match is None:
        return None
    base, variant = match.groups()
    return base if base != variant and (variant or base) == positive_id(release_id) else None


def positive_id(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        return ExternalIdentityRef(
            IdentityNamespace.LOCG, MetadataEntityKind.SERIES, str(value)
        ).external_id
    except ValueError:
        return None


def release_series_id(release: dict[str, object]) -> str | None:
    nested = release.get("series")
    nested_id = positive_id(nested.get("locg_series_id")) if isinstance(nested, dict) else None
    direct_id = positive_id(release.get("locg_series_id"))
    if nested_id and direct_id and nested_id != direct_id:
        raise WhatsNewSelectionError("This release has conflicting series IDs. Recheck releases.")
    return nested_id or direct_id


def selectable_release_id(release: dict[str, object]) -> str | None:
    """A release can be listed and linked to its edition without a series to review."""
    series = release.get("series")
    title = series.get("title") if isinstance(series, dict) else None
    if not isinstance(title, str) or not title.strip():
        return None
    return positive_id(release.get("locg_issue_id"))


def series_published_as_of(series: object, as_of: date) -> bool:
    """Compare against the feed's UTC observation day, not the viewer's clock."""
    return (
        isinstance(series, dict)
        and series.get("publication_state") == "published"
        and series.get("publication_as_of") == as_of.isoformat()
    )


def can_offer_watch(
    series_id: str | None, store_date: object, *, today: date, series_published: bool
) -> bool:
    return bool(
        series_id and isinstance(store_date, date) and store_date > today and not series_published
    )


@dataclass(frozen=True)
class ReleaseSelection:
    selection: WhatsNewSeriesSelection
    locg_series_id: str | None
    title: str
    publisher: str
    year: int | None
    store_date: date | None
    series_published: bool


async def load_release_selection(
    session: AsyncSession, cache_id: int, release_id: int
) -> ReleaseSelection:
    row = await session.scalar(
        select(WhatsNewReleaseCache)
        .where(WhatsNewReleaseCache.id == cache_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if row is None:
        raise WhatsNewSelectionError("These releases are no longer cached. Reload What's New.")
    payload = row.payload
    groups = [(payload.get("issues", []), payload.get("store_date"))]
    weeks = payload.get("weeks")
    if isinstance(weeks, list):
        groups.extend(
            (week.get("issues", []), week.get("store_date"))
            for week in weeks
            if isinstance(week, dict)
        )
    matches = [
        (release, group_date)
        for group, group_date in groups
        if isinstance(group, list)
        for release in group
        if isinstance(release, dict)
        and positive_id(release.get("locg_issue_id")) == str(release_id)
    ]
    if not matches:
        raise WhatsNewSelectionError("This release changed or was removed. Reload What's New.")
    contexts = []
    for release, group_date in matches:
        series = release.get("series")
        publisher = release.get("publisher")
        if not isinstance(series, dict) or not selectable_release_id(release):
            raise WhatsNewSelectionError("This release has no series title. Recheck releases.")
        year = series.get("start_year")
        contexts.append(
            {
                "locg_series_id": release_series_id(release),
                "title": series["title"][:512],
                "publisher": str(publisher.get("name", ""))[:255]
                if isinstance(publisher, dict)
                else "",
                "year": year if type(year) is int and 1 <= year <= 9999 else None,
                "store_date": _release_date(release.get("store_date") or group_date),
            }
        )
    if any(context != contexts[0] for context in contexts[1:]):
        raise WhatsNewSelectionError("This release has conflicting series evidence. Reload it.")
    context = contexts[0]
    fingerprint = hashlib.sha256(
        json.dumps(context, sort_keys=True, default=str).encode()
    ).hexdigest()
    as_of = row.fetched_at.astimezone(UTC).date()
    return ReleaseSelection(
        WhatsNewSeriesSelection(cache_id=cache_id, release_id=release_id, fingerprint=fingerprint),
        context["locg_series_id"],
        context["title"],
        context["publisher"],
        context["year"],
        context["store_date"],
        any(series_published_as_of(release.get("series"), as_of) for release, _ in matches),
    )


def _release_date(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _release_rows(payload: dict[str, object]) -> Iterator[tuple[dict[str, object], object]]:
    groups = [(payload.get("issues"), payload.get("store_date"))]
    weeks = payload.get("weeks")
    if isinstance(weeks, list):
        groups.extend(
            (week.get("issues"), week.get("store_date")) for week in weeks if isinstance(week, dict)
        )
    for releases, group_date in groups:
        if not isinstance(releases, list):
            continue
        for release in releases:
            if isinstance(release, dict):
                yield release, group_date


def _available_release_series_id(
    release: dict[str, object], group_date: object, as_of: date
) -> str | None:
    """Observed release dates invite confirmation, not proof of provider identity."""
    observed_date = _release_date(release.get("store_date") or group_date)
    if observed_date is None or observed_date > as_of or not selectable_release_id(release):
        return None
    try:
        return release_series_id(release)
    except WhatsNewSelectionError:
        return None


def watched_release_id(payload: dict[str, object], identity: str) -> int | None:
    """Pick a representative release only from the exact watched series."""
    for release, _ in _release_rows(payload):
        series = release.get("series")
        if not isinstance(series, dict):
            continue
        ids = [
            positive_id(value)
            for value in (series.get("locg_series_id"), release.get("locg_series_id"))
            if value is not None
        ]
        if identity not in ids:
            continue
        if any(value != identity for value in ids):
            raise WhatsNewSelectionError(
                "This release has conflicting series IDs. Refresh What's New and try again."
            )
        if identifier := selectable_release_id(release):
            return int(identifier)
    return None


@dataclass(frozen=True)
class ReleaseSeriesEvidence:
    claims: dict[str, dict[IdentityNamespace, str]]
    published: set[str]
    series_by_native_id: dict[tuple[IdentityNamespace, str], str]
    available_by_date: set[str] = field(default_factory=set)

    @property
    def published_claims(self) -> dict[str, dict[IdentityNamespace, str]]:
        return {key: self.claims[key] for key in self.published}


def release_series_evidence(
    *payloads: dict[str, object],
    as_of: date | tuple[date, ...],
    series_ids: set[str] | None = None,
    available_as_of: date | None = None,
) -> ReleaseSeriesEvidence:
    """Identity and publication are separate facts; neither comes from a title or store date."""
    evidence: dict[str, dict[IdentityNamespace, str]] = {}
    disputed: set[str] = set()
    not_published: set[str] = set()
    issue_owners: dict[str, str] = {}
    provider_owners: dict[tuple[IdentityNamespace, str], str] = {}
    available: set[str] = set()
    observations = (as_of,) * len(payloads) if isinstance(as_of, date) else as_of
    for payload, observed in zip(payloads, observations, strict=True):
        for release, group_date in _release_rows(payload):
            series = release.get("series")
            direct = positive_id(release.get("locg_series_id"))
            if not isinstance(series, dict):
                if direct:
                    disputed.add(direct)
                continue
            nested = positive_id(series.get("locg_series_id")) or ""
            if (
                available_as_of is not None
                and (series_ids is None or (nested or direct) in series_ids)
                and (
                    available_id := _available_release_series_id(
                        release, group_date, available_as_of
                    )
                )
            ):
                available.add(available_id)
            if not nested or (release.get("locg_series_id") is not None and direct != nested):
                disputed.add(nested)
                if direct:
                    disputed.add(direct)
            issue = positive_id(release.get("locg_issue_id"))
            if issue and (other := issue_owners.setdefault(issue, nested)) != nested:
                disputed.update((other, nested))
            if not issue:
                disputed.add(nested)
            selected = series_ids is None or nested in series_ids
            if selected and not series_published_as_of(series, observed):
                not_published.add(nested)
            claims = evidence.setdefault(nested, {}) if selected else None
            for namespace in (
                IdentityNamespace.COMICVINE,
                IdentityNamespace.METRON,
                IdentityNamespace.GCD,
            ):
                value = series.get(f"{namespace.value}_series_id")
                if (
                    claims is not None
                    and value is not None
                    and (
                        type(value) is not int
                        or not 0 < value < 2**63
                        or claims.setdefault(namespace, str(value)) != str(value)
                    )
                ):
                    disputed.add(nested)
                # Even an unwatched series can invalidate a watched provider identity.
                if type(value) is int and 0 < value < 2**63:
                    owner = provider_owners.setdefault((namespace, str(value)), nested)
                    if owner != nested:
                        disputed.update((owner, nested))
                        provider_owners[namespace, str(value)] = ""
    consistent = {
        identity: claims for identity, claims in evidence.items() if identity not in disputed
    }
    return ReleaseSeriesEvidence(
        consistent, consistent.keys() - not_published, provider_owners, available
    )


async def validate_release_selection(
    session: AsyncSession, selection: WhatsNewSeriesSelection
) -> ReleaseSelection:
    context = await load_release_selection(session, selection.cache_id, selection.release_id)
    if context.selection.fingerprint != selection.fingerprint:
        raise WhatsNewSelectionError("This release changed. Reload What's New before adding it.")
    return context


async def link_confirmed_release(
    session: AsyncSession,
    selection: WhatsNewSeriesSelection,
    series_id: int,
    actor_user_id: int,
    *,
    reviewed_link: WhatsNewExistingLink | None = None,
) -> None:
    """Called inside the normal Add transaction, after the user's explicit choice."""
    context = await validate_release_selection(session, selection)
    if context.locg_series_id is None:
        return  # A sparse release may add a series, but cannot acquire an invented link.
    claims = (
        await session.scalars(
            select(SeriesExternalIdentity)
            .where(
                SeriesExternalIdentity.identity_namespace == IdentityNamespace.LOCG,
                or_(
                    SeriesExternalIdentity.series_id == series_id,
                    SeriesExternalIdentity.external_id == context.locg_series_id,
                ),
            )
            .with_for_update()
        )
    ).all()
    if claims:
        if not (
            len(claims) == 1
            and (
                claims[0].series_id == series_id
                and claims[0].external_id == context.locg_series_id
                and claims[0].verification_state is IdentityVerificationState.VERIFIED
            )
        ):
            raise WhatsNewSelectionError(
                "This release already has a different or disputed series link."
            )
    else:
        identity = ExternalIdentityRef(
            IdentityNamespace.LOCG, MetadataEntityKind.SERIES, context.locg_series_id
        )
        await confirm_locg_series_selection(
            session,
            IdentityEventRequest(
                uuid4(),
                series_id,
                IdentityVerificationAction.CONFIRM,
                IdentityEventEvidence(
                    ExactIdentityEvidence(identity, IdentityEvidenceKind.USER_SELECTION),
                    context.selection.fingerprint,
                    locator=IdentityEvidenceLocator(
                        IdentityEvidenceRecordKind.LOCG_RELEASE, selection.release_id
                    ),
                ),
                actor=IdentityEventActor.USER,
                actor_user_id=actor_user_id,
                review_revision=1,
            ),
        )
    from pullbox.services.series_interest import promote_confirmed_watch

    await promote_confirmed_watch(
        session, context.locg_series_id, series_id, actor_user_id, reviewed_link=reviewed_link
    )


async def local_release_series(
    session: AsyncSession, identities: Iterable[str]
) -> dict[str, Series]:
    ids = set(identities)
    if not ids:
        return {}
    rows = await session.execute(
        select(SeriesExternalIdentity.external_id, Series)
        .join(Series, Series.id == SeriesExternalIdentity.series_id)
        .where(
            SeriesExternalIdentity.identity_namespace == IdentityNamespace.LOCG,
            SeriesExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
            SeriesExternalIdentity.external_id.in_(ids),
        )
    )
    return {external_id: series for external_id, series in rows}
