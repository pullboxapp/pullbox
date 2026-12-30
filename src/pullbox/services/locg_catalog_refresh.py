"""Read a complete linked LOCG catalog, then apply it under the normal refresh locks."""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from itertools import batched

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.type_semantics import canonical_issue_type_for_series_type
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus, IssueType
from pullbox.models.series import SeriesType
from pullbox.providers.metadata.locg import (
    CatalogCacheMissError,
    CatalogPreviewError,
    CatalogSelection,
    LocgDeniedError,
    LocgDiscovery,
    LocgPausedError,
    SeriesHit,
)
from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues
from pullbox.schemas.metadata_sources import SourcePolicyRead
from pullbox.services import locg_series_editor
from pullbox.services.locg_addresses import remember_addresses, remember_series_address
from pullbox.services.locg_budget import MAX_INTERVAL
from pullbox.services.locg_editions import collected_series, remember_volumes, volume_type
from pullbox.services.locg_issue_linking import catalog_request
from pullbox.services.locg_refresh import eligible, supplement
from pullbox.services.metadata_assembly import assemble_metadata
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_identity_attachment import attach_verified_identities
from pullbox.services.metadata_series_refresh_state import RefreshEntityState, SeriesRefreshState
from pullbox.services.series_sync_waits import ProviderWaitError

_LOCG = IdentityNamespace.LOCG
_ISSUE = MetadataEntityKind.ISSUE
NEEDS_MATCH = "LOCG: confirm a matching issue with Link provider before refreshing this series."
NEEDS_STANDALONE_ISSUE = (
    "LOCG: a standalone publication needs a single verified issue. "
    "Review the issue link under Metadata Sources."
)

type PendingMatch = tuple[int, str, str]  # Library ID, designation, expected LOCG issue ID.


def review_notice(numbers: Sequence[str]) -> str:
    sample = ", ".join(f"#{n}" for n in numbers[:5])
    return (
        f"LOCG: {len(numbers)} unconfirmed ({sample}). Use Link provider on each issue to review."
    )


def _linked(entity: RefreshEntityState) -> str | None:
    return next((ref.external_id for ref in entity.identities if ref.namespace is _LOCG), None)


def linked_series(reader: LocgDiscovery | None, state: SeriesRefreshState) -> str | None:
    return _linked(state.series) if reader else None


def linked_issue_count(state: SeriesRefreshState) -> int:
    return sum(_linked(issue) is not None for issue in state.issues)


def standalone_format(series_type: str | None, sole_issue_type: IssueType | None) -> bool:
    # Older records can carry the format only on their sole issue.
    return series_type != SeriesType.STANDARD or sole_issue_type not in (None, IssueType.ISSUE)


def _standalone(state: SeriesRefreshState) -> bool:
    if _collected(state):
        return False
    sole_issue_type = state.issues[0].issue_type if len(state.issues) == 1 else None
    return standalone_format(state.series.values.series_type, sole_issue_type)


def _collected(state: SeriesRefreshState) -> bool:
    kind = state.series.values.series_type
    return (
        kind is not None
        and kind in SeriesType
        and collected_series(SeriesType(kind), len(state.issues))
    )


def _exact_standalone(state: SeriesRefreshState, selection: CatalogSelection) -> bool:
    if len(state.issues) != 1 or len(selection.issues) != 1 or selection.publication is not None:
        return False
    member, hit = state.issues[0], selection.issues[0]
    return _linked(member) == str(hit.id) and member.values.issue_number_text == hit.text


@dataclass(frozen=True)
class Catalog:
    selection: CatalogSelection
    profile: tuple[datetime, SeriesHit] | None
    fill_only: bool = False

    def supplement_series(
        self, snapshot: MetadataSnapshot, policies: Sequence[SourcePolicyRead]
    ) -> MetadataSnapshot:
        if not self.profile:
            return snapshot
        checked, hit = self.profile
        fields = locg_series_editor.profile_values(hit)
        if snapshot.values.year_end and hit.year and hit.year > snapshot.values.year_end:
            fields.pop("year_start", None)
        if (
            hit.overview
            and hit.overview.year_end
            and snapshot.values.year_start
            and hit.overview.year_end < snapshot.values.year_start
        ):
            fields.pop("year_end", None)
        return supplement(snapshot, fields, checked, policies)


async def read_catalog(
    reader: LocgDiscovery | None,
    state: SeriesRefreshState,
    *,
    stepwise: bool = False,
    cache_only: bool = False,
    cache_first: bool = False,
    waits: dict[str, ProviderWaitError] | None = None,
) -> tuple[Catalog | None, str | None]:
    parent_id = linked_series(reader, state)
    if not reader or not parent_id:
        return None, None
    if state.catalog_exclusions:
        return None, "LOCG: this catalog has excluded editions and cannot be extended."
    if state.series.values.series_type not in SeriesType:
        return None, "LOCG: review the series type before refreshing this catalog."
    standalone = _standalone(state)
    if standalone and (len(state.issues) != 1 or not _linked(state.issues[0])):
        return None, NEEDS_STANDALONE_ISSUE
    reviewed = state.issues[0].edition if standalone else None
    linked = {
        key: member.values.issue_number_text for member in state.issues if (key := _linked(member))
    }
    if not linked and not any(
        (member.values.store_date or member.identities)
        and not any(ref.namespace is _LOCG for ref, _, _ in member.claims)
        for member in state.issues
    ):
        return None, NEEDS_MATCH
    try:
        parent = SeriesHit(id=int(parent_id), title=state.series.values.title or "LOCG")
        async with asyncio.timeout(75):
            usage = await reader.store.diagnostics() if reader.store else None
            held = bool(usage and usage.hold)
            selection = await reader.refresh_catalog(
                parent,
                stepwise=stepwise,
                revalidate=not held and not cache_first,
                cache_only=cache_only,
                standalone=standalone,
                reviewed=reviewed.publication if reviewed else None,
                linked_volumes={n: k for k, n in linked.items() if n} if not standalone else None,
                allow_volumes=not standalone and not _collected(state),
            )
    except CatalogCacheMissError:
        if all(ref.namespace is _LOCG for ref in state.series.identities):
            raise
        return None, None
    except LocgDeniedError as exc:
        return None, f"LOCG: {exc} Check LOCG access in Metadata settings."
    except (CatalogPreviewError, LocgPausedError) as exc:
        if (
            waits is None
            and stepwise
            and cache_first
            and not cache_only
            and isinstance(exc, LocgPausedError)
            and exc.status not in (401, 403)
            and all(ref.namespace is _LOCG for ref in state.series.identities)
        ):
            raise ProviderWaitError.from_locg(exc) from exc
        if waits is not None and isinstance(exc, LocgPausedError) and exc.status not in (401, 403):
            waits["locg"] = ProviderWaitError.from_locg(exc)
            return None, None
        return None, str(exc)
    except (OSError, RuntimeError, ValueError) as exc:
        if waits is not None and isinstance(exc, OSError):
            waits["locg"] = ProviderWaitError(60, "LOCG", reason="temporary outage", outage=True)
            return None, None
        return None, "LOCG could not finish the issue catalog. Try again later."
    if standalone and not _exact_standalone(state, selection):
        return None, (
            "LOCG: the catalog does not match the single linked issue. "
            "Review the series and issue links. No LOCG issues were added."
        )
    offered = {str(row.id): row.text for row in selection.issues}
    if any(offered.get(key) != number for key, number in linked.items()):
        return None, "LOCG: a verified issue is missing or renumbered. Review the issue links."
    if selection.ambiguous_volumes:
        sample = ", ".join(f"#{n}" for n in selection.ambiguous_volumes[:5])
        return (
            Catalog(selection, None, fill_only=True),
            f"LOCG lists multiple printings for {sample}. "
            "These volumes were not added or changed. Use Link provider to review existing books.",
        )
    notice = (
        f"{usage.message} Used the cached LOCG catalog without a live check."
        if usage and held
        else None
    )
    return Catalog(selection, None, fill_only=held), notice


async def read_profile(
    reader: LocgDiscovery,
    catalog: Catalog,
    snapshot: MetadataSnapshot,
    *,
    policies: Sequence[SourcePolicyRead],
    context: locg_series_editor.ProfileContext | None = None,
    cache_only: bool = False,
    cache_first: bool = False,
    waits: dict[str, ProviderWaitError] | None = None,
) -> tuple[Catalog, str | None]:
    # Exact pages also supply editor comparisons when all library fields are locked.
    context = context or locg_series_editor.ProfileContext()
    if not context.slug and not any(
        eligible(snapshot, key, policies) for key in ("title", "publisher", "year_start")
    ):
        return catalog, None
    parent = catalog.selection.series
    hit, notice = await fetch_profile(
        reader,
        str(parent.id),
        parent.title,
        context,
        cache_first=cache_first,
        cache_only=cache_only,
        waits=waits,
    )
    return (Catalog(catalog.selection, hit) if hit else catalog), notice


async def fetch_profile(
    reader: LocgDiscovery,
    parent_id: str,
    title: str,
    context: locg_series_editor.ProfileContext,
    *,
    cache_first: bool,
    cache_only: bool = False,
    waits: dict[str, ProviderWaitError] | None = None,
) -> tuple[tuple[datetime, SeriesHit] | None, str | None]:
    if cache_first and context.cached and str(context.cached[1].id) == parent_id:
        return context.cached, None
    if cache_only:
        return None, None
    try:
        async with asyncio.timeout(MAX_INTERVAL + 20):
            hit = await reader.editor_series(
                title,
                parent_id,
                remote=True,
                revalidate=not cache_first,
                slug=context.slug,
            )
    except LocgDeniedError as exc:
        return None, f"LOCG: {exc} Check LOCG access in Metadata settings."
    except (CatalogPreviewError, LocgPausedError) as exc:
        if waits is not None and isinstance(exc, LocgPausedError) and exc.status not in (401, 403):
            waits["locg"] = ProviderWaitError.from_locg(exc)
            return None, None
        return None, str(exc)
    except (OSError, RuntimeError, ValueError) as exc:
        if waits is not None and isinstance(exc, OSError):
            waits["locg"] = ProviderWaitError(60, "LOCG", reason="temporary outage", outage=True)
            return None, None
        hit = None
    if (
        not hit
        or str(hit[1].id) != parent_id
        or len(hit[1].title) > 500
        or len(hit[1].publisher or "") > 255
    ):
        return None, "LOCG series details were unavailable. The catalog was verified separately."
    return hit, None


def _offer_date(
    existing: RefreshEntityState, incoming: date, policies: Sequence[SourcePolicyRead]
) -> bool:
    # Don't reassemble thousands of unchanged issues. A matching date can
    # still change ownership when the operator promotes LOCG in Settings.
    current = existing.values.store_date
    if not current:
        return True
    baseline = existing.baseline
    if not policies or not baseline or current != baseline.values.store_date:
        return False
    if incoming == current and any(
        o.field == "store_date" and o.copied_from == "locg" for o in baseline.origins
    ):
        return False
    return eligible(baseline, "store_date", policies)


async def apply_catalog(
    session: AsyncSession,
    series: Series,
    state: SeriesRefreshState,
    catalog: Catalog,
    now: datetime,
    excluded: frozenset[int] = frozenset(),
    *,
    replace_managed: bool = False,
) -> tuple[tuple[int, ...], tuple[PendingMatch, ...]]:
    selection = catalog.selection
    if _linked(state.series) != str(selection.series.id) or state.catalog_exclusions:
        raise ValueError("The linked LOCG series changed.")
    if (
        series.series_type != state.series.values.series_type
        or (_standalone(state) and not _exact_standalone(state, selection))
        or (_collected(state) and not selection.volume_format)
    ):
        raise ValueError("The linked LOCG series changed.")
    if catalog.profile and catalog.profile[1].overview:
        await locg_series_editor.remember_selection(
            session, series.id, catalog.profile[1], checked_at=catalog.profile[0]
        )
    elif catalog.profile:
        await remember_series_address(session, series.id, catalog.profile[1])
    by_number = {i.values.issue_number_text: i for i in state.issues}
    if len(by_number) != len(state.issues):
        raise ValueError("The library has ambiguous issue numbers.")
    if selection.volume_format and not any(
        (member := by_number.get(item.text)) and _linked(member) == str(item.id)
        for item in selection.issues
    ):
        raise ValueError("Confirm a matching LOCG book before extending this collection.")
    new_count = sum(row.text not in by_number for row in selection.issues)
    if len(state.issues) + new_count > 10000:
        raise ValueError("The combined catalog exceeds the 10,000 issue limit.")
    rows = {
        i.id: i for i in await session.scalars(select(Issue).where(Issue.series_id == series.id))
    }
    created: list[int] = []
    review: list[PendingMatch] = []
    policies = state.policies if replace_managed and not catalog.fill_only else ()
    for group in batched(selection.issues, 200):
        pending = []
        for item in group:
            existing = by_number.get(item.text)
            if existing:
                if existing.local_id in excluded:
                    continue
                if _linked(existing) != str(item.id):
                    review.append((existing.local_id, item.text, str(item.id)))
                    continue
                issue = rows[existing.local_id]
                identities = existing.identities
            else:
                issue = Issue(
                    series_id=series.id,
                    issue_number=item.number,
                    issue_number_text=item.text,
                    status=IssueStatus.WANTED if series.monitored else IssueStatus.SKIPPED,
                    metadata_source="locg",
                )
                if selection.volume_format and item.publication:
                    issue.issue_type = canonical_issue_type_for_series_type(
                        volume_type(item.publication)
                    )
                session.add(issue)
                identities = (ExternalIdentityRef(_LOCG, _ISSUE, str(item.id)),)
            baseline = None
            if not existing or (
                item.store_date and _offer_date(existing, item.store_date, policies)
            ):
                snapshot = assemble_metadata(
                    _ISSUE,
                    identities,
                    [],
                    state.policies,
                    now=now,
                    current=existing.values
                    if existing
                    else MetadataValues(issue_number_text=item.text),
                    previous=existing.baseline if existing else None,
                    parent_identities=state.series.identities,
                )
                if item.store_date and eligible(snapshot, "store_date", policies):
                    snapshot = supplement(snapshot, {"store_date": item.store_date}, now, policies)
                    issue.store_date = item.store_date
                    baseline = snapshot
                elif not existing:
                    baseline = snapshot
            pending.append((issue, existing, item, baseline))
        await session.flush()
        requests = [
            catalog_request(selection.series, issue.id, item.id, selection.revision)
            for issue, old, item, _ in pending
            if not old
        ]
        if requests:
            await attach_verified_identities(session, requests, require_current_ownership=True)
            created.extend(request.local_id for request in requests)
        await remember_addresses(
            session, ((issue.id, item.id, item.slug) for issue, _, item, _ in pending)
        )
        if selection.volume_format:
            await remember_volumes(
                session,
                {
                    issue.id: item.publication
                    for issue, old, item, _ in pending
                    if not old and item.publication
                },
            )
        await save_metadata_baselines(
            session,
            [
                MetadataBaselineWrite(issue.id, baseline, old.baseline_revision if old else 0)
                for issue, old, _, baseline in pending
                if baseline
            ],
            workflow="catalog",
        )
    return tuple(created), tuple(review)
