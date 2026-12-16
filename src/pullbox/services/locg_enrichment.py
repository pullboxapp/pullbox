"""Offline LOCG fallback for a bounded enrichment selection, never a live reader."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models.series import SeriesType
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.services import locg_cache, locg_refresh
from pullbox.services.editor_observations import issue_bindings_for
from pullbox.services.metadata_series_refresh_state import RefreshEntityState, SeriesRefreshState

if TYPE_CHECKING:
    from collections.abc import Hashable

_LOCG = IdentityNamespace.LOCG
type Evidence = dict[str, tuple[datetime, object]]


def _verified(record: RefreshEntityState) -> str | None:
    return next((ref.external_id for ref in record.identities if ref.namespace is _LOCG), None)


async def read_cached(
    db: AsyncSession, state: SeriesRefreshState, gaps: dict[int, frozenset[str]]
) -> dict[int, Evidence]:
    """Key 0 is the series; issue keys are library IDs, not issue numbers."""
    series = state.series
    external_id = _verified(series)
    if not external_id or series.values.series_type != SeriesType.STANDARD:
        return {}
    try:
        parent = int(external_id)
    except ValueError:
        return {}
    now = datetime.now(UTC)
    results: dict[int, Evidence] = {}
    if gaps.get(0, frozenset()) & {"publisher", "year_start"}:
        profile = await locg_cache.peek_series(db, parent, series.values.title or "", now)
        if profile:
            checked, hit = profile
            fields: Evidence = {}
            if hit.publisher and len(hit.publisher) <= 255:
                fields["publisher"] = checked, hit.publisher
            if hit.year and (not series.values.year_end or hit.year <= series.values.year_end):
                fields["year_start"] = checked, hit.year
            results[0] = fields

    members = {
        identifier: issue
        for issue in state.issues
        if (identifier := _verified(issue))
        and issue.values.issue_number_text
        and gaps[issue.local_id]
        & {"description", "page_count", "store_date", "characters", "universes"}
    }
    if not members:
        return results
    bindings = await issue_bindings_for(db, [m.local_id for m in members.values()], series.local_id)
    requests: dict[str, tuple[str, Hashable]] = {}
    for identifier, member in members.items():
        binding = bindings.get(member.local_id, {}).get(_LOCG)
        if binding:
            requests[identifier] = member.values.issue_number_text or "", binding
    dates = {}
    details = await locg_cache.peek_details(db, parent, requests, now)
    for identifier, (number, _) in requests.items():
        pk = members[identifier].local_id
        if identifier in details:
            checked, detail = details[identifier]
            results[pk] = {
                key: (checked, value) for key, value in locg_refresh.detail_values(detail).items()
            }
            if detail.characters:
                results[pk]["characters"] = checked, detail.characters
            if detail.universes:
                results[pk]["universes"] = checked, detail.universes
        if "store_date" in gaps[pk] and "store_date" not in results.get(pk, {}):
            dates[identifier] = number
    for identifier, observation in (await locg_cache.peek_dates(db, parent, dates, now)).items():
        results.setdefault(members[identifier].local_id, {})["store_date"] = observation
    return results


def fill(
    snapshot: MetadataSnapshot, evidence: Evidence, missing: frozenset[str]
) -> MetadataSnapshot:
    """Configured providers win. Reject dates inconsistent with a newly supplied end year."""
    for key, (checked, value) in evidence.items():
        if key not in missing:
            continue
        if (
            key == "year_start"
            and snapshot.values.year_end
            and isinstance(value, int)
            and value > snapshot.values.year_end
        ):
            continue
        snapshot = locg_refresh.supplement(snapshot, {key: value}, checked)
    return snapshot
