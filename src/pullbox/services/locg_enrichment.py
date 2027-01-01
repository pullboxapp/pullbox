"""Offline LOCG evidence for a bounded enrichment selection, never a live reader."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models.series import SeriesType
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.schemas.metadata_sources import SourcePolicyRead
from pullbox.services import locg_cache, locg_issue_editor, locg_refresh, locg_series_editor
from pullbox.services.editor_observations import issue_bindings_for
from pullbox.services.issue_metadata_editor import custom_issue_value
from pullbox.services.metadata_edition_refresh import EditionOffer
from pullbox.services.metadata_editions import EDITION_FIELDS
from pullbox.services.metadata_series_refresh_state import RefreshEntityState, SeriesRefreshState

if TYPE_CHECKING:
    from collections.abc import Hashable

    from pullbox.providers.metadata.locg import IssueDetails

_LOCG = IdentityNamespace.LOCG
type Evidence = dict[str, tuple[datetime, object]]
CACHE_FIELDS = (
    locg_refresh.AUTOMATIC_DETAIL_FIELDS
    | {"title", "story_titles", "foc_date", "community_rating"}
    | EDITION_FIELDS
)


def _details(
    checked: datetime,
    detail: "IssueDetails",
    state: SeriesRefreshState,
    member: RefreshEntityState,
    editions: dict[int, EditionOffer] | None,
) -> Evidence:
    values = locg_refresh.detail_values(detail, include_story_title=True)
    if editions is not None:
        choices = locg_issue_editor.locg_choices(detail)
        for field in ("community_rating", "foc_date"):
            if field in choices:
                values[field] = custom_issue_value(field, choices[field])
        if price := locg_issue_editor.verified_dollar_price(
            replace(state, issues=(member,)), detail, checked
        ):
            choices["prices"] = price
        editions[member.local_id] = locg_issue_editor.edition_offer(detail, choices, checked)
    return {key: (checked, value) for key, value in values.items()}


def _verified(record: RefreshEntityState) -> str | None:
    return next((ref.external_id for ref in record.identities if ref.namespace is _LOCG), None)


async def read_cached(
    db: AsyncSession,
    state: SeriesRefreshState,
    gaps: dict[int, frozenset[str]],
    *,
    editions: dict[int, EditionOffer] | None = None,
) -> dict[int, Evidence]:
    """Key 0 is the series; issue keys are library IDs, not issue numbers."""
    series = state.series
    if edition := series.edition:
        from pullbox.services import locg_edition_parents

        evidence: dict[int, Evidence] = {}
        if gaps.get(0):
            parent_context = await locg_edition_parents.context(db, edition)
            if parent_context.cached:
                checked, hit = parent_context.cached
                evidence[0] = {
                    key: (checked, value)
                    for key, value in locg_edition_parents.values(hit).items()
                    if key in gaps[0]
                }
        member = next(
            (
                m
                for m in state.issues
                if m.local_id == edition.issue_id and _verified(m) == edition.external_id
            ),
            None,
        )
        if (
            not member
            or not member.values.issue_number_text
            or not gaps.get(member.local_id, frozenset()) & CACHE_FIELDS
        ):
            return evidence
        details = await locg_cache.peek_details(
            db,
            int(edition.parent_id),
            {edition.external_id: (member.values.issue_number_text, edition.binding)},
            datetime.now(UTC),
            require_binding=frozenset({edition.external_id}),
        )
        if cached := details.get(edition.external_id):
            checked, detail = cached
            evidence[member.local_id] = _details(checked, detail, state, member, editions)
        return evidence
    external_id = _verified(series)
    if not external_id:
        return {}
    collected = series.values.series_type != SeriesType.STANDARD
    try:
        parent = int(external_id)
    except ValueError:
        return {}
    now = datetime.now(UTC)
    results: dict[int, Evidence] = {}
    if gaps.get(0):
        ctx = await locg_series_editor.profile_context(db, series.local_id, external_id, now)
        profile = ctx.cached or await locg_cache.peek_series(
            db, parent, series.values.title or "", now
        )
        if profile:
            checked, hit = profile
            results[0] = {
                key: (checked, value)
                for key, value in locg_series_editor.profile_values(hit).items()
                if key in gaps[0] and (key != "title" or editions is not None)
            }

    # Nonstandard publications may also have an ordinary, verified parent.
    # Require the exact current binding, never a catalog-only date for these.
    members = {
        identifier: issue
        for issue in state.issues
        if (identifier := _verified(issue))
        and issue.values.issue_number_text
        and gaps[issue.local_id] & CACHE_FIELDS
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
    details = await locg_cache.peek_details(
        db, parent, requests, now, require_binding=frozenset(requests) if collected else frozenset()
    )
    for identifier, (number, _) in requests.items():
        pk = members[identifier].local_id
        if identifier in details:
            checked, detail = details[identifier]
            results[pk] = _details(checked, detail, state, members[identifier], editions)
        if not collected and "store_date" in gaps[pk] and "store_date" not in results.get(pk, {}):
            dates[identifier] = number
    for identifier, observation in (await locg_cache.peek_dates(db, parent, dates, now)).items():
        results.setdefault(members[identifier].local_id, {})["store_date"] = observation
    return results


def fill(
    snapshot: MetadataSnapshot,
    evidence: Evidence,
    missing: frozenset[str],
    policies: Sequence[SourcePolicyRead],
) -> MetadataSnapshot:
    """Rank only the preapproved fields against existing provider evidence."""
    # Story fallback is ranked after every explicit title, not as a direct offer.
    for key, (checked, value) in evidence.items():
        if key not in missing or (key == "title" and snapshot.entity_kind.value == "issue"):
            continue
        if (
            key == "year_start"
            and snapshot.values.year_end
            and isinstance(value, int)
            and value > snapshot.values.year_end
        ):
            continue
        if (
            key == "year_end"
            and snapshot.values.year_start
            and isinstance(value, int)
            and value < snapshot.values.year_start
        ):
            continue
        snapshot = locg_refresh.supplement(snapshot, {key: value}, checked, policies)
    return snapshot
