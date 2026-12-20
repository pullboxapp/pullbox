"""Corroborate existing issues after an explicit LOCG series confirmation."""

import asyncio
import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime
from uuid import uuid4

import structlog
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import ValidationError
from pullbox.core.metadata_identity import (
    ExactIdentityEvidence,
    ExternalIdentityRef,
    IdentityEvidenceKind,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.metadata_identity_events import (
    IdentityEventEvidence,
    IdentityEventRequest,
    IdentityEvidenceLocator,
    IdentityEvidenceRecordKind,
)
from pullbox.core.metadata_identity_state import (
    IdentityVerificationAction,
    IdentityVerificationState,
)
from pullbox.core.type_semantics import (
    TypeFamily,
    canonical_series_type_for_issue_type,
    issue_type_family,
)
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueType
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.series import IssueCatalogState, SeriesType
from pullbox.providers.metadata.locg import (
    CatalogPendingError,
    CatalogPreviewError,
    CatalogSelection,
    LocgDiscovery,
    LocgPausedError,
    Publication,
    SeriesHit,
)
from pullbox.schemas.series_metadata_links import IssueLinkSummary
from pullbox.services.locg_addresses import remember_addresses
from pullbox.services.locg_editions import collected_series, remember_volumes, volume_type
from pullbox.services.locg_releases import ReleaseIndex, release_index
from pullbox.services.metadata_identity_review import unlinked_issue_ids
from pullbox.services.metadata_locg_enrichment import ISSUE_CROSS_IDS
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.series_issue_linking import (
    ISSUE_CHECK_LIMIT,
    LibraryMember,
    attach_issue_groups,
    library_members,
)

logger = structlog.get_logger(__name__)
_LOCG = IdentityNamespace.LOCG
type Claims = dict[IdentityNamespace, str | None]


@dataclass(frozen=True)
class _Library:
    parent_revision: tuple[int, int]
    parents: Claims
    members: list[LibraryMember]
    claims: dict[int, Claims]
    collected: bool = False
    standard: bool = False

    def eligible(self, member: LibraryMember) -> bool:
        if self.collected:
            return issue_type_family(member.issue_type) == TypeFamily.COLLECTION
        return member.issue_type is IssueType.ISSUE or (
            self.standard
            and len(self.members) > 1
            and issue_type_family(member.issue_type) == TypeFamily.COLLECTION
        )


async def _library(
    db: AsyncSession, series_id: int, parent: SeriesHit, *, lock: bool = False
) -> _Library:
    series = select(Series.issue_catalog_state, Series.comicvine_id, Series.series_type).where(
        Series.id == series_id
    )
    status, cv, kind = (await db.execute(series.with_for_update() if lock else series)).one()
    if status is not IssueCatalogState.COMPLETE:
        raise CatalogPreviewError("The library catalog is incomplete.")
    members = await library_members(db, series_id, lock=lock)
    if len(members) > ISSUE_CHECK_LIMIT:
        raise CatalogPreviewError("Too many library issues for a single check.")
    parents: Claims = {}
    revision = None
    sources = select(SeriesExternalIdentity).where(SeriesExternalIdentity.series_id == series_id)
    for source in await db.scalars(sources.with_for_update() if lock else sources):
        verified = source.verification_state is IdentityVerificationState.VERIFIED
        parents[source.identity_namespace] = source.external_id if verified else None
        if source.identity_namespace is _LOCG and verified and source.external_id == str(parent.id):
            revision = (source.id, source.revision)
    if revision is None:
        raise CatalogPreviewError("The confirmed LOCG series link changed.")
    if cv is not None:
        cv_key = IdentityNamespace.COMICVINE
        if parents.setdefault(cv_key, str(cv)) != str(cv):
            parents[cv_key] = None
    claims: dict[int, Claims] = {member.id: {} for member in members}
    identities = select(IssueExternalIdentity).join(Issue).where(Issue.series_id == series_id)
    for claim in await db.scalars(identities.with_for_update() if lock else identities):
        if claim.issue_id not in claims:
            raise CatalogPreviewError("The library changed during the check.")
        claims[claim.issue_id][claim.identity_namespace] = (
            claim.external_id
            if claim.verification_state is IdentityVerificationState.VERIFIED
            else None
        )
    return _Library(
        revision,
        parents,
        members,
        claims,
        collected_series(kind, len(members)),
        kind == SeriesType.STANDARD,
    )


def _proof(
    library: _Library, member: LibraryMember, row: Publication, releases: ReleaseIndex
) -> str | None:
    """A number locates a candidate; only an exact day or paired IDs can verify it."""
    day = row.store_date
    if row.format_label:
        if not (library.collected or library.standard) or not day or member.sale != day:
            return None
        kind = canonical_series_type_for_issue_type(member.issue_type)
        if member.issue_type != IssueType.ISSUE and kind not in (
            SeriesType.VOLUME,
            volume_type(row),
        ):
            return None
    elif library.collected or member.issue_type != IssueType.ISSUE:
        return None
    exact = False
    release = None
    if member.number in releases.by_number or str(row.id) in releases.by_id:
        base = releases.base(member.number)
        # A parentless weekly record cannot prove a match. Only tolerate it
        # when the verified catalog and library independently agree on the day.
        if not base and day and member.sale == day:
            base = releases.unparented(member.number, row)
        if not base:
            return None
        release, slug = base
        if str(release["locg_issue_id"]) != str(row.id) or (row.slug and slug != row.slug):
            return None
        if (raw := release.get("store_date")) is not None:
            try:
                parsed = date.fromisoformat(str(raw))
            except ValueError:
                return None
            if parsed.isoformat() != raw or (day and day != parsed):
                return None
            day = parsed
        claims = library.claims[member.id]
        for key, namespace in ISSUE_CROSS_IDS.items():
            parent = release["series"].get(f"{namespace.value}_series_id")
            other = release.get(key)
            if (
                parent is not None
                and namespace in library.parents
                and str(parent) != library.parents[namespace]
            ):
                return None
            if other is None:
                continue
            if namespace in claims and claims[namespace] != str(other):
                return None
            if (
                namespace is IdentityNamespace.COMICVINE
                and member.comicvine_id is not None
                and str(member.comicvine_id) != str(other)
            ):
                return None
            if parent is not None and library.parents.get(namespace) == str(parent):
                exact |= claims.get(namespace) == str(other)
    if member.sale and day and member.sale != day:
        return None
    known_day = day or member.sale
    if row.year and known_day and row.year != known_day.year:
        return None
    if not exact and not (member.sale and member.sale == day):
        return None
    return hashlib.sha256(
        json.dumps(
            [
                library.parent_revision,
                member.id,
                member.number,
                str(member.sale),
                row.model_dump(mode="json"),
                release,
            ],
            sort_keys=True,
        ).encode()
    ).hexdigest()


def catalog_request(
    parent: SeriesHit, issue_id: int, external_id: int, proof: str
) -> IdentityEventRequest:
    identity = ExternalIdentityRef(_LOCG, MetadataEntityKind.ISSUE, str(external_id))
    return IdentityEventRequest(
        uuid4(),
        issue_id,
        IdentityVerificationAction.VERIFY,
        IdentityEventEvidence(
            ExactIdentityEvidence(identity, IdentityEvidenceKind.PROVIDER_RESULT),
            proof,
            locator=IdentityEvidenceLocator(IdentityEvidenceRecordKind.LOCG_CATALOG, parent.id),
            parent_identity=ExternalIdentityRef(_LOCG, MetadataEntityKind.SERIES, str(parent.id)),
        ),
    )


async def _apply(
    db: AsyncSession,
    library: _Library,
    parent: SeriesHit,
    catalog: dict[str, Publication],
    now: datetime,
    *,
    excluded: frozenset[int] = frozenset(),
) -> set[int]:
    releases = await release_index(db, parent, now)
    if releases is None:
        raise CatalogPreviewError("The cached release evidence is incomplete.")
    counts = Counter(item.number for item in library.members)
    groups = []
    routes = {}
    for member in library.members:
        if (
            member.id in excluded
            or not library.eligible(member)
            or counts[member.number] != 1
            or _LOCG in library.claims[member.id]
        ):
            continue
        row = catalog.get(member.number)
        if row and (proof := _proof(library, member, row, releases)):
            groups.append([catalog_request(parent, member.id, row.id, proof)])
            routes[member.id] = (member.id, row.id, row.slug)
    linked = await attach_issue_groups(db, groups)
    await remember_addresses(db, (routes[key] for key in linked))
    await remember_volumes(
        db,
        {
            m.id: catalog[m.number]
            for m in library.members
            if m.id in linked and catalog[m.number].format_label
        },
    )
    return linked


async def link_refresh_siblings(
    db: AsyncSession, series_id: int, selection: CatalogSelection, now: datetime
) -> tuple[set[int], frozenset[int]]:
    """Use the completed refresh pages, never an issue lookup or a nested commit."""
    try:
        library = await _library(db, series_id, selection.series, lock=True)
    except CatalogPreviewError:
        # An incomplete library can still refresh its previously confirmed issues.
        return set(), frozenset()
    rows = {item.text: item.publication for item in selection.issues if item.publication}
    removed = await unlinked_issue_ids(db, series_id)
    excluded = frozenset(
        member.id
        for member in library.members
        if member.id in removed
        and (row := rows.get(member.number))
        and ExternalIdentityRef(_LOCG, MetadataEntityKind.ISSUE, str(row.id)) in removed[member.id]
    )
    try:
        linked = await _apply(db, library, selection.series, rows, now, excluded=excluded)
    except CatalogPreviewError:
        # Incomplete release evidence cannot confirm a sibling. Already verified
        # links and independent providers can still refresh.
        linked = set()
    return linked, excluded


async def check_series_issues(
    db: AsyncSession,
    reader: LocgDiscovery,
    series_id: int,
    parent: SeriesHit,
    *,
    stepwise: bool = False,
    resuming: bool = False,
) -> dict[str, object]:
    """The series is already committed. An unavailable check must never undo that choice."""
    try:
        before = await _library(db, series_id, parent)
        await db.rollback()
        pending = [m for m in before.members if not before.claims[m.id].get(_LOCG)]
        linked: set[int] = set()
        # A catalog number cannot corroborate itself. Avoid spending quota if no
        # existing issue even has an independent day or provider identity.
        if any(
            before.eligible(m)
            and _LOCG not in before.claims[m.id]
            and (m.sale or before.claims[m.id])
            for m in pending
        ):
            async with asyncio.timeout(75):
                catalog = await reader.linking_publications(
                    parent, stepwise=stepwise, collected=before.collected
                )
            async with metadata_write_scope(db):
                if before != await _library(db, series_id, parent, lock=True):
                    raise CatalogPreviewError("The library changed during the check.")
                now = reader.store.now() if reader.store else datetime.now(UTC)
                linked = await _apply(db, before, parent, catalog, now)
            await db.commit()
        review = [m for m in pending if m.id not in linked]
        summary = IssueLinkSummary(
            linked=len(linked), unmatched=len(review), examples=[m.number for m in review[:5]]
        )
        return {
            "issue_links": summary.model_dump(),
            "review_issues": [{"id": m.id, "number": m.number} for m in review],
        }
    except CatalogPendingError as pending_page:
        return {"catalog_progress": pending_page.progress}
    except (
        CatalogPreviewError,
        LocgPausedError,
        OSError,
        ValueError,
        ValidationError,
        SQLAlchemyError,
    ) as exc:
        await db.rollback()
        if resuming and isinstance(exc, (CatalogPreviewError, LocgPausedError)):
            raise
        logger.warning(
            "locg_series_issue_check_unavailable", series_id=series_id, reason=type(exc).__name__
        )
        return {"issue_links": IssueLinkSummary(unavailable=True).model_dump()}
