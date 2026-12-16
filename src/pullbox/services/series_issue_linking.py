"""Match an existing series' issues without importing or refreshing their metadata."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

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
from pullbox.models.series import IssueCatalogState
from pullbox.schemas.metadata_sources import ProviderIssueRead
from pullbox.schemas.series_metadata_links import IssueLinkSummary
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
        )
        .where(Issue.series_id == series_id)
        .order_by(Issue.id)
        .limit(ISSUE_CHECK_LIMIT + 1)
    )
    if lock:
        query = query.with_for_update()
    return [
        LibraryMember(pk, normalize_issue_number_text(text or number), cv, title, cover, sale, kind)
        for pk, text, number, cv, title, cover, sale, kind in await session.execute(query)
    ]


@dataclass(frozen=True)
class SeriesIssueCheck:
    before: list[LibraryMember]
    catalog: SourceSeriesBundle | None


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
    return SeriesIssueCheck(before, bundle)


def _corroborated(member: LibraryMember, row: ProviderIssueRead) -> bool:
    if (
        member.cover
        and row.cover_date
        and (member.cover.year, member.cover.month) != (row.cover_date.year, row.cover_date.month)
    ):
        return False
    if member.sale and row.store_date:
        return member.sale == row.store_date
    title = " ".join((member.title or "").casefold().split())
    return bool(
        member.cover
        and row.cover_date
        and title
        and title == " ".join((row.title or "").casefold().split())
    )


def _matches(
    member: LibraryMember,
    row: ProviderIssueRead,
    parents: set[IdentityNamespace],
    claims: dict[IdentityNamespace, IssueExternalIdentity],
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
    return exact or _corroborated(member, row)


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
    bundle = check.catalog
    if bundle is None:
        return IssueLinkSummary(unavailable=True), {}
    status = await session.scalar(select(Series.issue_catalog_state).where(Series.id == series_id))
    if status is not IssueCatalogState.COMPLETE:
        return IssueLinkSummary(unavailable=True), {}
    members = await library_members(session, series_id, lock=True)
    if members != check.before:
        return IssueLinkSummary(unavailable=True), {}
    profile = bundle.series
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

    rows: dict[str, ProviderIssueRead | None] = {}
    for item in bundle.issues:
        try:
            number = normalize_issue_number_text(item.issue_number_text)
        except ValueError:
            continue
        # Two printings of the same number need an explicit choice.
        rows[number] = None if number in rows else item
    counts = Counter(member.number for member in members)
    groups = []
    for member in members:
        row = rows.get(member.number)
        known = claims[member.id]
        if row is None or counts[member.number] != 1 or not _matches(member, row, paired, known):
            continue
        refs = _identities(row, MetadataEntityKind.ISSUE)
        additions = [
            _request(bundle, row, ref, member.id)
            for ref in refs
            if ref.namespace not in known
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
        if member.id in linked and (candidate := rows.get(member.number)) is not None:
            matches[member.id] = candidate
            continue
        current = claims[member.id].get(profile.identity_namespace)
        if current is None or current.verification_state is not IdentityVerificationState.VERIFIED:
            unmatched.append(member.number)
    return IssueLinkSummary(
        linked=len(linked), unmatched=len(unmatched), examples=unmatched[:5]
    ), matches
