"""Refresh one verified issue without changing its designation, ownership or files."""

import asyncio
import hashlib
from datetime import UTC, datetime

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import ExternalIdentityRef, MetadataEntityKind, MetadataSource
from pullbox.core.operation_logging import committed_event
from pullbox.models import Issue, Series
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.providers.metadata.locg import LocgDeniedError, LocgDiscovery, LocgPausedError
from pullbox.schemas.issue_metadata_links import (
    PRICE_REVIEW_NOTICE,
    RATING_REVIEW_NOTICE,
    IssueRefreshRead,
)
from pullbox.schemas.metadata_sources import ProviderIssueRead, SourceStatus
from pullbox.services import editor_observations, gcd_variants, locg_refresh
from pullbox.services.gcd_edition_fallback import LOCAL_MISSES
from pullbox.services.gcd_unnumbered import is_gcd_unnumbered, recheck_standalone_issue
from pullbox.services.locg_budget import DetailTiming, access_kind
from pullbox.services.metadata_acceptance import (
    ISSUE_REFRESH,
    Decision,
    accepted_fields,
    source_decision,
)
from pullbox.services.metadata_assembly import RATING_REVIEW, fill_issue_title, note_locg_offers
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_credits import write_issue_credits
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_edition_refresh import (
    PRICE_REVIEW,
    apply_verified_editions,
    provider_offers,
)
from pullbox.services.metadata_entity_values import apply_issue_metadata_values
from pullbox.services.metadata_identity_review import unlinked_issue_ids, unlinked_series_ids
from pullbox.services.metadata_issue_collection import catalog_only, save_issue_catalog
from pullbox.services.metadata_locg_enrichment import (
    enrich_issue_snapshot,
    read_issue_release_facts,
    read_series_release_facts,
)
from pullbox.services.metadata_read_cache import comparison_times, source_read_cache
from pullbox.services.metadata_refresh_snapshot import fetch_metadata_snapshot
from pullbox.services.metadata_series_refresh_state import read_series_refresh_state
from pullbox.services.metadata_source_notices import source_access_detail
from pullbox.services.metadata_sources import load_source_runtime
from pullbox.services.metadata_story_titles import gcd_inferences
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.metron_crosslinks import (
    IssueCrossReferenceConflictError,
    attach_links,
    issue_links,
    with_verified_links,
)
from pullbox.services.series_metadata_links import SOURCE_LABELS
from pullbox.services.series_sync_waits import ProviderWaitError

logger = structlog.get_logger(__name__)


class IssueRefreshConflictError(ValueError):
    """An operator-safe explanation from local validation, never provider error text."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(detail)


async def refresh_issue_from_sources(
    session: AsyncSession,
    issue_id: int,
    *,
    gcd_api_enabled: bool,
    registry: MetadataSourceRegistry | None = None,
    locg: LocgDiscovery | None = None,
    cache_first: bool = False,
    series_sync: bool = False,
    only_sources: frozenset[str] | None = None,
    scoped_link: bool = False,
    locg_timing: DetailTiming | None = None,
    defer: dict[str, ProviderWaitError] | None = None,
) -> IssueRefreshRead:
    """Read/fetch/revalidate/apply in a caller-owned transaction, never an archive writer."""
    if session.new or session.dirty or session.deleted:
        raise ValueError("Finish pending library changes before refreshing metadata.")
    series_id = await session.scalar(select(Issue.series_id).where(Issue.id == issue_id))
    if series_id is None:
        raise NotFoundError("Issue", issue_id)
    before = await read_series_refresh_state(session, series_id, issue_ids=(issue_id,))
    member = before.issues[0]
    if not member.identities:
        raise ValueError("Link a verified metadata provider to this issue before refreshing.")
    release_facts = await read_series_release_facts(
        session, before.series.identities, now=datetime.now(UTC), members=before.issues
    )
    issue_release_facts = await read_issue_release_facts(session, before, release_facts)
    if registry is None:
        registry = MetadataSourceRegistry(
            await load_source_runtime(session, gcd_api_enabled=gcd_api_enabled),
            gcd_api_enabled=gcd_api_enabled,
            read_cache=source_read_cache(session),
            total_timeout=60,
        )
    experimental = await locg_refresh.prepare_issue(session, locg, before)
    unlinked = await unlinked_issue_ids(session, series_id, issue_id)
    excluded_parents = frozenset(await unlinked_series_ids(session, series_id))
    if only_sources is not None:
        if "locg" not in only_sources:
            experimental = None
        elif not experimental:
            raise IssueRefreshConflictError(
                "changed_link", "LOCG is unavailable or its link changed."
            )
    await session.rollback()
    fields = ISSUE_REFRESH
    if not before.series.values.publisher:
        fields = fields - {"imprint"}
    try:
        async with asyncio.timeout(65) as budget:
            started = datetime.now(UTC)
            fetched = await fetch_metadata_snapshot(
                registry,
                MetadataEntityKind.ISSUE,
                member.identities,
                now=started,
                requested_fields=fields,
                cache_first=cache_first,
                current=member.values,
                previous=member.baseline,
                overrides=member.overrides,
                replace_managed=True,
                parent_identities=before.series.identities,
                reviewed_issue_year=before.series.values.year_start,
                edition_witnesses=member.witnesses,
                gcd_edition=member.gcd_edition,
                include_issue_contents=True,
                only_sources=only_sources,
                excluded_crosslinks=frozenset(unlinked.get(issue_id, ())),
            )
            metron = next(
                (
                    item
                    for item in fetched.candidates
                    if isinstance(item, ProviderIssueRead)
                    and item.source is MetadataSource.METRON_API
                ),
                None,
            )
            additions: tuple[ExternalIdentityRef, ...] = ()
            if metron and (only_sources is None or scoped_link):
                additions = await issue_links(
                    registry,
                    metron,
                    before.series.claims,
                    (
                        (ref.namespace.value, ref.external_id, str(status), revision)
                        for ref, status, revision in member.claims
                    ),
                    excluded_parents=excluded_parents,
                )
    except IssueCrossReferenceConflictError as exc:
        raise IssueRefreshConflictError("provider_identity", str(exc)) from exc
    except TimeoutError as exc:
        raise ValueError(
            "Metadata refresh timed out. No issue metadata was changed; retry later."
        ) from exc
    # The snapshot assembler has already checked the linked issue and parent IDs.
    # A newer API record can legitimately be absent from the installed dump.
    api_accounted = any(
        isinstance(item, ProviderIssueRead) and item.source is MetadataSource.GCD_API_V2
        for item in fetched.candidates
    ) or (
        series_sync
        and defer is not None
        and any(
            outcome.source is MetadataSource.GCD_API_V2 and ProviderWaitError.from_source(outcome)
            for outcome in fetched.outcomes
        )
    )
    failures = [
        item
        for item in fetched.outcomes
        if item.status
        not in {
            SourceStatus.OK,
            SourceStatus.NOT_QUERIED,
        }
        and not (
            api_accounted
            and item.source is MetadataSource.GCD_LOCAL
            and item.status in LOCAL_MISSES
        )
        and (
            (only_sources is not None and not scoped_link)
            or item.status not in {SourceStatus.DISABLED, SourceStatus.FEATURE_DISABLED}
        )
    ]
    if series_sync:
        for failure in failures.copy():
            wait = ProviderWaitError.from_source(failure)
            if wait is None:
                continue
            if defer is None:
                raise wait
            defer[failure.source.value] = wait
            failures.remove(failure)
    notices = []
    for outcome in failures:
        if outcome.source is MetadataSource.GCD_LOCAL and outcome.status is SourceStatus.NOT_FOUND:
            notices.append(
                "GCD Local: linked issue not found in this dump. "
                "Update the local catalog or check the GCD link."
            )
            continue
        action = source_access_detail(outcome) or (
            "linked issue not found; review the provider match"
            if source_decision(outcome.status) == Decision.NEEDS_RETRIEVAL
            else "could not refresh this issue; check Metadata settings"
        )
        notices.append(f"{SOURCE_LABELS[outcome.source]}: {action}.")
    if any(
        not isinstance(item, ProviderIssueRead)
        or (
            not is_gcd_unnumbered(item)
            and normalize_issue_number_text(item.issue_number_text)
            != member.values.issue_number_text
        )
        for item in fetched.candidates
    ):
        raise IssueRefreshConflictError(
            "number_mismatch",
            "The provider changed this issue's exact number. Review the match before retrying; "
            "no metadata was changed.",
        )
    result = IssueRefreshRead(
        issue_id=issue_id, outcomes=failures, notices=notices, source_results=fetched.outcomes
    )
    detail = None
    comparison_only = experimental is not None and not locg_refresh.can_supply_detail(
        fetched.snapshot, before.policies
    )
    # Priority controls what can be applied, not which alternatives the editor can show.
    # A comparison alone must not turn a failed primary refresh into a success.
    comparison_needed = not (failures and not fetched.candidates) and not (
        series_sync
        and experimental
        and experimental.last
        and experimental.is_fresh(experimental.last[0])
    )
    if experimental and (not comparison_only or comparison_needed):
        try:
            # A queued detail read has its own bounded budget after the other
            # providers. A foreground request still honors its overall deadline.
            async with asyncio.timeout_at(None if series_sync else budget.when()):
                detail, notice = await locg_refresh.issue_details(
                    experimental,
                    before,
                    cache_first=cache_first or (series_sync and comparison_only),
                    defer_waits=series_sync,
                    timing=locg_timing,
                )
        except LocgPausedError as exc:
            if defer is None:
                raise
            defer["locg"] = ProviderWaitError.from_locg(exc)
            notice = None
        except ProviderWaitError as blocked:
            if defer is None:
                raise
            defer["locg"] = blocked
            notice = None
        except LocgDeniedError as exc:
            result.locg_deferral = access_kind(exc.status, exc.challenge_confirmed)
            notice = None
        except TimeoutError:
            notice = "LOCG issue check timed out. Try again later."
        if notice:
            result.notices.append(notice)
    elif (
        experimental
        and series_sync
        and experimental.last
        and experimental.is_fresh(experimental.last[0])
        and not failures
    ):
        detail = await locg_refresh.refresh_values(experimental, before, *experimental.last)
    if series_sync and not fetched.candidates and detail is None and (result.notices or defer):
        # Keep the individual outcomes even if no source succeeded. Do not write
        # a new baseline for a failed lookup.
        return result
    if result.locg_deferral and not fetched.candidates:
        # No provider data to write. Preserve other source failures for review.
        return result
    available = comparison_only or any(
        item.status in {SourceStatus.OK, SourceStatus.NOT_QUERIED} for item in fetched.outcomes
    )
    if not fetched.candidates and detail is None and (failures or not available):
        guidance = " ".join(result.notices) or "Check Metadata settings or try again later."
        raise ValueError(
            f"No linked provider could refresh this issue. No metadata was changed. {guidance}"
        )
    profiles = [item for item in fetched.candidates if isinstance(item, ProviderIssueRead)]
    catalogs = profiles.copy()
    catalogs.extend(
        await catalog_only(
            registry,
            before,
            (item.source for item in fetched.outcomes if item.status is SourceStatus.NOT_QUERIED),
        )
    )
    variants = (
        await gcd_variants.issue_variants(registry, before, catalogs)
        if not series_sync
        and gcd_api_enabled
        and (only_sources is None or "gcd_api_v2" in only_sources)
        else ()
    )
    async with metadata_write_scope(session):
        await session.execute(
            select(MetadataSourceConfig)
            .order_by(MetadataSourceConfig.source)
            .with_for_update(read=True)
        )
        await session.execute(select(Series.id).where(Series.id == series_id).with_for_update())
        await session.execute(select(Issue.id).where(Issue.id == issue_id).with_for_update())
        current = await read_series_refresh_state(session, series_id, issue_ids=(issue_id,))
        if before != current:
            raise IssueRefreshConflictError(
                "concurrent_change",
                "Issue metadata, identities or source settings changed. Retry the refresh; "
                "no metadata was changed.",
            )
        for item in catalogs:
            if is_gcd_unnumbered(item):
                await recheck_standalone_issue(session, registry, series_id, issue_id, item)
        rechecked_facts = await read_series_release_facts(
            session,
            current.series.identities,
            now=datetime.now(UTC),
            lock=True,
            members=current.issues,
        )
        if rechecked_facts != release_facts:
            raise IssueRefreshConflictError(
                "expired_release",
                "Cached release facts changed or expired during refresh. Retry the refresh; "
                "no metadata was changed.",
            )
        rechecked_issues = await read_issue_release_facts(session, current, rechecked_facts)
        if rechecked_issues != issue_release_facts:
            raise IssueRefreshConflictError(
                "changed_release",
                "Cached release issue matches changed during refresh. Retry the refresh; "
                "no metadata was changed.",
            )
        release = next((item for item in rechecked_issues if item.local_id == issue_id), None)
        if (
            only_sources is not None
            and "locg" not in only_sources
            and release
            and release.origin.match_kind == "locg_primary"
        ):
            release = None
        snapshot = enrich_issue_snapshot(
            fetched.snapshot,
            release,
            now=datetime.now(UTC),
            policies=current.policies if not member.gcd_edition else (),
        )
        issue = await session.get(Issue, issue_id)
        assert issue is not None
        offers = provider_offers(
            profiles,
            datetime.now(UTC),
            reviewed_gcd=member.gcd_edition is not None,
        )
        field_offers = {field: ranks.copy() for field, ranks in fetched.offers.items()}
        if experimental and detail:
            confirmed = await locg_refresh.prepare_issue(session, locg, current)
            if (
                not confirmed
                or confirmed.binding != experimental.binding
                or not experimental.same_address(confirmed)
            ):
                raise IssueRefreshConflictError(
                    "changed_link", "The LOCG issue link changed. Retry the refresh."
                )
            snapshot = locg_refresh.supplement(
                snapshot, detail.values, detail.checked, current.policies
            )
            note_locg_offers(
                field_offers, MetadataEntityKind.ISSUE, detail.values, current.policies
            )
            if detail.edition:
                offers.append(detail.edition)
            await experimental.remember(session)
        snapshot = fill_issue_title(
            snapshot,
            profiles,
            current.policies,
            locg_title=detail.story_title if detail else None,
            locg_checked=detail.checked if detail else None,
            inferred=await gcd_inferences(session, issue_id, catalogs),
        )
        snapshot = apply_verified_editions(snapshot, offers, current.policies)
        if RATING_REVIEW in snapshot.diagnostics:
            result.rating_review = True
            result.notices.insert(len(result.outcomes), RATING_REVIEW_NOTICE)
        if PRICE_REVIEW in snapshot.diagnostics:
            result.price_review = True
            result.notices.insert(len(result.outcomes), PRICE_REVIEW_NOTICE)
        if metron and additions:
            await attach_links(
                session,
                additions,
                hashlib.sha256(metron.model_dump_json().encode()).hexdigest(),
                series_id,
                metron.series_external_id,
                parents=current.series.identities,
                issue_id=issue_id,
                metron_issue_id=metron.external_id,
            )
            snapshot = with_verified_links(snapshot, additions)
        if metron:
            from pullbox.services.issue_reference_pages import remember_metron_pages

            await remember_metron_pages(session, [(issue_id, metron)])
        if (
            current.series.values.publisher
            and snapshot.values.imprint
            and snapshot.values.imprint != member.values.imprint
        ):
            imprint = current.publisher_names.imprint(
                current.series.values.publisher, snapshot.values.imprint
            )
            snapshot = snapshot.model_copy(
                update={"values": snapshot.values.model_copy(update={"imprint": imprint})}
            )
        result.changed_fields = accepted_fields(member, snapshot)
        apply_issue_metadata_values(issue, snapshot.values)
        await write_issue_credits(session, {issue_id: snapshot.values.credits})
        await save_metadata_baselines(
            session,
            [
                MetadataBaselineWrite(
                    issue_id, snapshot, member.baseline_revision, offers=field_offers
                )
            ],
            workflow="refresh",
        )
        await save_issue_catalog(session, issue_id, catalogs)
        # Only verified detail responses, never the sparse rows of a series catalog.
        remote = [
            p
            for p in profiles
            if p.source not in {MetadataSource.COMICVINE_LOCAL, MetadataSource.GCD_LOCAL}
        ]
        if remote:
            bindings = await editor_observations.issue_bindings(session, issue_id, series_id)
            checked = (
                await comparison_times(session, registry, remote, started) if cache_first else {}
            )
            for profile in remote:
                await editor_observations.remember(
                    session, bindings, profile, checked.get(profile.source, started)
                )
        await gcd_variants.save_variants(session, issue_id, variants)
        await session.flush()
    committed_event(
        session,
        logger,
        "metadata_issue_source_refreshed",
        outcome="partial" if result.notices or result.locg_deferral else "completed",
        sources=[item.source.value for item in profiles] + (["locg"] if detail else []),
        issue_id=issue_id,
        series_id=series_id,
        partial=bool(result.notices or result.locg_deferral),
    )
    return result
