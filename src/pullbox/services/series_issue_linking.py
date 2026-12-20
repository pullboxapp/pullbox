"""Match an existing series' issues without importing or refreshing their metadata."""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from pullbox import config
from pullbox.core.issue_barcodes import barcode_gtin
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.core.metadata_identity_events import IdentityEventRequest
from pullbox.core.metadata_identity_state import (
    IdentityReviewRequiredError,
    IdentityVerificationState,
)
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueType
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.series import IssueCatalogState, SeriesType
from pullbox.schemas.metadata_sources import ProviderIssueRead
from pullbox.schemas.series_metadata_links import IssueLinkSummary
from pullbox.services.gcd_unnumbered import automatic_unnumbered_problem, is_gcd_unnumbered
from pullbox.services.gcd_variants import cached_variant_codes
from pullbox.services.issue_upc_matching import catalog_codes, issue_code, library_codes
from pullbox.services.locg_cache import peek_dates
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_identity_attachment import (
    IdentityAttachmentConflictError,
    attach_verified_identities,
)
from pullbox.services.metadata_series_adoption import (
    SourceSeriesBundle,
    _identities,
    _request,
    fetch_source_series_bundle,
)
from pullbox.services.metadata_series_refresh_state import (
    SeriesRefreshState,
    read_series_refresh_state,
)
from pullbox.services.metadata_sources import load_source_runtime

ISSUE_CHECK_LIMIT = 10_000


@dataclass(frozen=True)
class LibraryMember:
    id: int
    number: str
    comicvine_id: int | None
    title: str | None
    cover: date | None
    sale: date | None
    issue_type: IssueType
    codes: frozenset[str] = frozenset()
    alternative_number: str | None = None
    isbns: frozenset[str] = frozenset()


async def library_members(
    session: AsyncSession, series_id: int, *, lock: bool = False
) -> list[LibraryMember]:
    query = (
        select(
            Issue.id,
            Issue.issue_number_text,
            Issue.issue_number,
            Issue.comicvine_id,
            Issue.title,
            Issue.release_date,
            Issue.store_date,
            Issue.issue_type,
            Issue.alternative_number,
        )
        .where(Issue.series_id == series_id)
        .order_by(Issue.id)
        .limit(ISSUE_CHECK_LIMIT + 1)
    )
    if lock:
        query = query.with_for_update()
    return [
        LibraryMember(
            pk,
            normalize_issue_number_text(text or number),
            cv,
            title,
            cover,
            sale,
            kind,
            alternative_number=alternative,
        )
        for pk, text, number, cv, title, cover, sale, kind, alternative in await session.execute(
            query
        )
    ]


@dataclass(frozen=True)
class SeriesIssueCheck:
    before: list[LibraryMember]
    catalog: SourceSeriesBundle | None


async def with_catalog_variants(
    registry: MetadataSourceRegistry, bundle: SourceSeriesBundle
) -> SourceSeriesBundle:
    if bundle.series.source is not MetadataSource.GCD_API_V2 or not any(
        issue_code(row) for row in bundle.issues
    ):
        return bundle
    codes = await cached_variant_codes(registry, bundle.series.external_id)
    return replace(bundle, gcd_variant_upcs=codes)


async def prepare_issue_check(
    session: AsyncSession,
    series_id: int,
    registry: MetadataSourceRegistry,
    source: MetadataSource,
    external_id: str,
    revision: int,
) -> SeriesIssueCheck | None:
    before = await library_members(session, series_id)
    if not before:
        return None
    if len(before) > ISSUE_CHECK_LIMIT:
        return SeriesIssueCheck(before, None)
    # Never keep a database transaction open across provider pagination.
    await session.rollback()
    try:
        bundle = await fetch_source_series_bundle(
            registry, source, external_id, source_revision=revision, timeout=15
        )
        seen: set[ExternalIdentityRef] = set()
        for item in bundle.issues:
            refs = _identities(item, MetadataEntityKind.ISSUE)
            if (
                item.source is not source
                or item.series_external_id != external_id
                or seen.intersection(refs)
            ):
                return SeriesIssueCheck(before, None)
            seen.update(refs)
    except ValueError:
        # A series can be valid even when its catalog is unavailable or incomplete.
        return SeriesIssueCheck(before, None)
    return SeriesIssueCheck(before, await with_catalog_variants(registry, bundle))


async def corroborating_members(
    db: AsyncSession, series_id: int, members: list[LibraryMember]
) -> list[LibraryMember]:
    """Verified, current issue evidence is useful even before its date is saved."""
    if not members:
        return members
    locg = config.get_settings().metadata_locg_experimental_enabled
    codes = await library_codes(db, series_id, {m.id: m.number for m in members}, include_locg=locg)
    members = [
        replace(
            m,
            codes=frozenset(value for scheme, value in codes[m.id] if scheme == "upc"),
            isbns=frozenset(value for scheme, value in codes[m.id] if scheme == "isbn"),
        )
        if m.id in codes
        else m
        for m in members
    ]
    if not locg:
        return members
    parent = await db.scalar(
        select(SeriesExternalIdentity.external_id)
        .join(Series)
        .where(
            Series.id == series_id,
            Series.series_type == SeriesType.STANDARD,
            SeriesExternalIdentity.identity_namespace == IdentityNamespace.LOCG,
            SeriesExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
        )
    )
    if not parent or not parent.isdecimal():
        return members
    ids = dict(
        (
            await db.execute(
                select(IssueExternalIdentity.issue_id, IssueExternalIdentity.external_id)
                .join(Issue)
                .where(
                    Issue.series_id == series_id,
                    Issue.issue_type == IssueType.ISSUE,
                    IssueExternalIdentity.identity_namespace == IdentityNamespace.LOCG,
                    IssueExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
                )
            )
        )
        .tuples()
        .all()
    )
    dates = await peek_dates(
        db,
        int(parent),
        {ids[m.id]: m.number for m in members if m.id in ids and not m.sale},
        datetime.now(UTC),
    )
    return [
        replace(m, sale=dates[ids[m.id]][1]) if not m.sale and ids.get(m.id, "") in dates else m
        for m in members
    ]


def project_standalone(bundle: SourceSeriesBundle) -> SourceSeriesBundle:
    """Keep [nn] in the source cache and #1 in the library, without a number alias."""
    return replace(
        bundle,
        issues=(bundle.issues[0].model_copy(update={"issue_number_text": "1"}),),
        uses_library_number=True,
    )


async def standalone_link_problem(
    registry: MetadataSourceRegistry, state: SeriesRefreshState, bundle: SourceSeriesBundle
) -> str | None:
    if (
        len(state.issues) != 1
        or bundle.catalog_total != 1
        or len(bundle.issues) != 1
        or bundle.excluded_issues
        or state.catalog_exclusions
    ):
        return "A standalone match requires one library issue and one complete GCD listing."
    row = bundle.issues[0]
    if (
        not is_gcd_unnumbered(row)
        or row.series_external_id != bundle.series.external_id
        or state.issues[0].values.issue_number_text != "1"
    ):
        return "The issue number or parent series does not match."
    return await automatic_unnumbered_problem(registry, state, bundle.series, row)


def _numbered_singleton(members: list[LibraryMember], bundle: SourceSeriesBundle) -> bool:
    return (
        bundle.series.identity_namespace is IdentityNamespace.GCD
        and bundle.series.issue_count in (None, 1)
        and not bundle.uses_library_number
        and len(members) == len(bundle.issues) == bundle.catalog_total == 1
        and not bundle.excluded_issues
        and members[0].number == bundle.issues[0].issue_number_text == "1"
    )


def _candidates(
    members: list[LibraryMember], bundle: SourceSeriesBundle
) -> dict[int, tuple[ProviderIssueRead, bool]]:
    """Check number and barcode uniqueness across the entire catalog, not one page."""
    counts = Counter(m.number for m in members)
    library = Counter(code for member in members for code in member.codes)
    catalog = catalog_codes((*bundle.issues, *bundle.excluded_issues))
    catalog.update(bundle.gcd_variant_upcs or ())
    rows: dict[str, ProviderIssueRead | None] = {}
    for item in bundle.issues:
        if (
            item.source != bundle.series.source
            or item.series_external_id != bundle.series.external_id
        ):
            return {}
        try:
            number = normalize_issue_number_text(item.issue_number_text)
        except ValueError:
            continue
        rows[number] = None if number in rows else item
    eligible = {}
    singleton = _numbered_singleton(members, bundle)
    for member in members:
        row = rows.get(member.number)
        if row is None or counts[member.number] != 1:
            continue
        if singleton:
            if member.sale and row.store_date and member.sale != row.store_date:
                continue
            if row.gcd_store_date_unverified or (
                row.edition_printing and row.edition_printing.base_printing is False
            ):
                continue
            if (
                member.sale
                and row.gcd_store_date_partial
                and not member.sale.isoformat().startswith(row.gcd_store_date_partial)
            ):
                continue
            isbn = barcode_gtin("isbn", row.edition_printing.isbn if row.edition_printing else None)
            if isbn and member.isbns and member.isbns != {isbn}:
                continue
        code = issue_code(row)
        match = False
        if code and member.codes:
            if member.codes != {code} or catalog[code] != 1 or library[code] != 1:
                # A date or title must not paper over an edition conflict.
                continue
            match = (
                (member.issue_type is IssueType.ISSUE or singleton)
                and not bundle.uses_library_number
                and (
                    row.source is not MetadataSource.GCD_API_V2
                    or bundle.gcd_variant_upcs is not None
                )
            )
        # A title and cover month alone cannot identify a special or a collected volume.
        if (
            singleton
            and member.issue_type is not IssueType.ISSUE
            and not match
            and not (member.sale and member.sale == row.store_date)
        ):
            continue
        # A projected [nn] has independent edition proof, not a fabricated date.
        eligible[member.id] = (row, match or bundle.uses_library_number)
    return eligible


def corroborated_ids(members: list[LibraryMember], bundle: SourceSeriesBundle) -> set[str]:
    """Preflight only. The writer checks ownership, duplicate numbers and all claims again."""
    candidates = _candidates(members, bundle)
    singleton = _numbered_singleton(members, bundle)
    return {
        row.external_id
        for member in members
        if (member.issue_type is IssueType.ISSUE or bundle.uses_library_number or singleton)
        and member.id in candidates
        for row, matched in (candidates[member.id],)
        if _corroborated(member, row, matched)
    }


def _corroborated(member: LibraryMember, row: ProviderIssueRead, edition_match: bool) -> bool:
    # Only compare numeric legacy numbers, after the unique primary number and parent.
    saved = (member.alternative_number or "").strip()
    supplied = row.alternative_number_choice or ""
    comparable = saved.isdecimal() and supplied.isdecimal()
    if comparable and int(saved) != int(supplied):
        return False
    if (
        member.cover
        and row.cover_date
        and (member.cover.year, member.cover.month) != (row.cover_date.year, row.cover_date.month)
    ):
        return False
    if member.sale and row.store_date:
        return member.sale == row.store_date
    if edition_match:
        return True
    title = " ".join((member.title or "").casefold().split())
    other_title = " ".join((row.title or "").casefold().split())
    if not member.cover or not row.cover_date:
        return False
    return title == other_title if title and other_title else comparable


def _matches(
    member: LibraryMember,
    row: ProviderIssueRead,
    parents: set[IdentityNamespace],
    claims: dict[IdentityNamespace, IssueExternalIdentity],
    edition_match: bool,
) -> bool:
    exact = False
    for ref in _identities(row, MetadataEntityKind.ISSUE):
        if ref.namespace is IdentityNamespace.COMICVINE and member.comicvine_id is not None:
            if member.comicvine_id != int(ref.external_id):
                return False
            exact |= ref.namespace is row.identity_namespace or ref.namespace in parents
        known = claims.get(ref.namespace)
        if known is not None:
            if (
                known.external_id != ref.external_id
                or known.verification_state is not IdentityVerificationState.VERIFIED
            ):
                return False
            exact |= ref.namespace in parents
    return exact or _corroborated(member, row, edition_match)


async def attach_issue_groups(
    session: AsyncSession, groups: list[list[IdentityEventRequest]]
) -> set[int]:
    if not groups:
        return set()
    try:
        await attach_verified_identities(
            session,
            [request for group in groups for request in group],
            require_current_ownership=True,
        )
    except (IdentityAttachmentConflictError, IdentityReviewRequiredError):
        # Each attempt owns a savepoint. Isolate an existing decision or ownership
        # conflict without splitting one issue's native and cross-provider IDs.
        if len(groups) == 1:
            return set()
        mid = len(groups) // 2
        return await attach_issue_groups(session, groups[:mid]) | await attach_issue_groups(
            session, groups[mid:]
        )
    return {group[0].local_id for group in groups}


async def link_existing_issues(
    session: AsyncSession, series_id: int, check: SeriesIssueCheck
) -> tuple[IssueLinkSummary, dict[int, ProviderIssueRead]]:
    from pullbox.services.metadata_identity_review import unlinked_issue_ids, unlinked_series_ids

    bundle = check.catalog
    if bundle is None:
        return IssueLinkSummary(unavailable=True), {}
    status = await session.scalar(select(Series.issue_catalog_state).where(Series.id == series_id))
    if status is not IssueCatalogState.COMPLETE:
        return IssueLinkSummary(unavailable=True), {}
    members = await library_members(session, series_id, lock=True)
    if members != check.before:
        return IssueLinkSummary(unavailable=True), {}
    members = await corroborating_members(session, series_id, members)
    profile = bundle.series
    excluded = await unlinked_series_ids(session, series_id)
    if excluded:
        profile = profile.model_copy(
            update={"cross_identities": [r for r in profile.cross_identities if r not in excluded]}
        )
    unlinked = await unlinked_issue_ids(session, series_id)
    parents = dict(
        (
            await session.execute(
                select(
                    SeriesExternalIdentity.identity_namespace, SeriesExternalIdentity.external_id
                ).where(
                    SeriesExternalIdentity.series_id == series_id,
                    SeriesExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
                )
            )
        )
        .tuples()
        .all()
    )
    if parents.get(profile.identity_namespace) != profile.external_id or any(
        ref.entity_kind is not MetadataEntityKind.SERIES
        or parents.get(ref.namespace) != ref.external_id
        for ref in profile.cross_identities
    ):
        return IssueLinkSummary(unavailable=True), {}
    paired = {ref.namespace for ref in profile.cross_identities}
    claims: dict[int, dict[IdentityNamespace, IssueExternalIdentity]] = defaultdict(dict)
    for claim in await session.scalars(
        select(IssueExternalIdentity)
        .options(
            load_only(
                IssueExternalIdentity.issue_id,
                IssueExternalIdentity.identity_namespace,
                IssueExternalIdentity.external_id,
                IssueExternalIdentity.verification_state,
            )
        )
        .join(Issue)
        .where(Issue.series_id == series_id)
        .execution_options(populate_existing=True)
    ):
        claims[claim.issue_id][claim.identity_namespace] = claim

    if len(members) == 1 and len(bundle.issues) == 1 and is_gcd_unnumbered(bundle.issues[0]):
        # Series confirmation has locked and verified the parent. Only read the
        # local catalog here; never fetch provider details inside the write.
        runtime = await load_source_runtime(
            session, gcd_api_enabled=False, sources=frozenset({MetadataSource.GCD_LOCAL})
        )
        state = await read_series_refresh_state(session, series_id)
        if await standalone_link_problem(MetadataSourceRegistry(runtime), state, bundle) is None:
            bundle = project_standalone(bundle)

    candidates = _candidates(members, bundle)
    groups = []
    for member in members:
        if member.id not in candidates:
            continue
        row, edition_match = candidates[member.id]
        known = claims[member.id]
        if not _matches(member, row, paired, known, edition_match):
            continue
        refs = _identities(row, MetadataEntityKind.ISSUE)
        additions = [
            _request(bundle, row, ref, member.id)
            for ref in refs
            if ref.namespace not in known
            and ref not in unlinked.get(member.id, ())
            and (
                ref.namespace == profile.identity_namespace
                or (profile.source is MetadataSource.METRON_API and ref.namespace in paired)
            )
        ]
        if additions:
            groups.append(additions)
    linked = await attach_issue_groups(session, groups)
    unmatched = []
    matches = {}
    for member in members:
        if member.id in linked:
            matches[member.id] = candidates[member.id][0]
            continue
        current = claims[member.id].get(profile.identity_namespace)
        if current is None or current.verification_state is not IdentityVerificationState.VERIFIED:
            unmatched.append(member.number)
    return IssueLinkSummary(
        linked=len(linked), unmatched=len(unmatched), examples=unmatched[:5]
    ), matches
