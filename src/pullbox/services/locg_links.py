"""Explicit linking against the experimental discovery cache, without enrichment."""

import hashlib
import hmac
import json
from dataclasses import dataclass
from typing import TypedDict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.type_semantics import TypeFamily, issue_type_family
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueType
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueIdentityEvent,
    SeriesExternalIdentity,
    SeriesIdentityEvent,
)
from pullbox.providers.metadata.locg import (
    CatalogPreviewError,
    LocgDiscovery,
    Publication,
    SeriesHit,
)
from pullbox.schemas.issue_metadata_links import IssueLinkCurrent, IssueLinksRead
from pullbox.schemas.series_metadata_links import SeriesLinksRead
from pullbox.services import locg_editions
from pullbox.services.issue_metadata_links import read_issue_links
from pullbox.services.locg_addresses import (
    publication_page,
    remember_addresses,
    remember_series_address,
)
from pullbox.services.locg_releases import release_candidate, release_series_candidate
from pullbox.services.locg_series_add import locg_confirmation, record_edition_identity
from pullbox.services.locg_series_editor import remember_selection
from pullbox.services.metadata_identity_review import (
    confirm_locg_issue_selection,
    confirm_locg_series_selection,
    is_explicit_unlink,
)
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.series_metadata_links import read_series_links


async def available_series(session: AsyncSession, local_id: int) -> SeriesLinksRead:
    links = await read_series_links(session, local_id, gcd_api_enabled=False, locg_enabled=True)
    if not any(source.source == "locg" for source in links.sources):
        raise CatalogPreviewError("This series cannot take a new LOCG link. Reload the series.")
    return links


async def linked_parent(
    session: AsyncSession, local_id: int, parent_id: str
) -> tuple[IssueLinksRead, SeriesHit, int]:
    links = await read_issue_links(session, local_id, gcd_api_enabled=False, locg_enabled=True)
    if not any(
        source.source == "locg" and source.series_external_id == parent_id
        for source in links.sources
    ):
        raise CatalogPreviewError("Check the verified LOCG series link and reopen this issue.")
    parent_revision = await session.scalar(
        select(SeriesExternalIdentity.revision).where(
            SeriesExternalIdentity.series_id == links.current.series_id,
            SeriesExternalIdentity.identity_namespace == IdentityNamespace.LOCG,
            SeriesExternalIdentity.external_id == parent_id,
            SeriesExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
        )
    )
    if parent_revision is None:
        raise CatalogPreviewError("Link the series to LOCG before browsing its issues.")
    return links, SeriesHit(id=int(parent_id), title=links.current.series_title), parent_revision


def series_result(hit: SeriesHit) -> dict[str, object]:
    return dict(
        source="locg",
        identity_namespace="locg",
        external_id=str(hit.id),
        title=hit.title,
        year_start=hit.year,
        publisher=hit.publisher,
        issue_count=hit.issue_count,
    )


def edition_result(parent: SeriesHit, row: Publication) -> dict[str, object]:
    return {
        **series_result(parent),
        "external_id": str(row.id),
        "edition_parent_id": str(parent.id),
        "title": row.title,
        "year_start": row.year,
        "issue_count": 1,
        "format_label": row.format_label or "Single publication",
        "store_date": row.store_date.isoformat() if row.store_date else None,
    }


def issue_designation(current: IssueLinkCurrent) -> str:
    try:
        return normalize_issue_number_text(current.issue_number_text)
    except ValueError as exc:
        raise CatalogPreviewError(
            "This issue does not have a supported LOCG issue number."
        ) from exc


@dataclass(frozen=True)
class IssueOptions:
    current: dict[str, object]
    revision: str
    publications: tuple[Publication, ...]
    number: str

    def result(self, row: Publication) -> dict[str, object]:
        result: dict[str, object] = dict(
            source="locg",
            identity_namespace="locg",
            external_id=str(row.id),
            title=row.title,
            year=row.year,
            page_url=publication_page(str(row.id), row.slug),
        )
        if row.format_label:
            result.update(
                format_label=row.format_label,
                store_date=row.store_date.isoformat() if row.store_date else None,
            )
        else:
            result["issue_number_text"] = self.number
        return result


async def issue_options(
    session: AsyncSession,
    reader: LocgDiscovery,
    parent: SeriesHit,
    issue: IssueLinksRead,
    issue_id: int,
) -> IssueOptions:
    """Browse and confirm from the same complete, verified parent catalog."""
    number = issue_designation(issue.current)
    current = issue.current.model_dump(mode="json")
    target = await locg_editions.target(session, issue.current.series_id)
    editions = reader.linked_editions(parent, number, collected=target.accepts_volumes)
    if target.collected and not editions:
        raise CatalogPreviewError(
            "LOCG could not verify numbered collected volumes. Check the series link."
        )
    if editions is not None:
        rows, revision = editions
        book = target.issue
        if target.accepts_volumes and rows:
            book = await session.get(Issue, issue_id)
            if (
                book
                and issue_type_family(book.issue_type) != TypeFamily.COLLECTION
                and (target.collected or book.issue_type != IssueType.ISSUE)
            ):
                raise CatalogPreviewError("Review the collected volume format before linking.")
        if not book or book.id != issue_id:
            raise CatalogPreviewError(
                "LOCG lists only collected editions or specials here. "
                "Check the series link and book format on Series Details."
            )
        if not rows:
            raise CatalogPreviewError(
                "No LOCG edition matches this issue number. Check the series link and edition."
            )
        current.update(
            format_label=book.issue_type.display_name or target.kind.ui_display_name,
            store_date=book.store_date.isoformat() if book.store_date else None,
        )
        return IssueOptions(current, revision, rows, number)
    hit, revision = reader.link_issue(parent, number)
    return IssueOptions(current, revision, (hit,) if hit else (), number)


async def cached_release_result(
    session: AsyncSession,
    reader: LocgDiscovery,
    parent: SeriesHit,
    issue: IssueLinksRead,
    *,
    browsing: bool = False,
) -> tuple[dict[str, object], str] | None:
    store = reader.store
    # A partial, duplicate or disputed catalog must never be bypassed using the feed.
    if (
        not store
        or reader.has_link_catalog(parent)
        or await store.has_link_catalog(session, parent.id)
    ):
        return None
    result = await release_candidate(
        session, issue, parent, issue_designation(issue.current), store.now()
    )
    if browsing and not result and (await store.diagnostics()).hold:
        raise CatalogPreviewError(
            "Live LOCG lookups are paused. No matching release could be verified "
            "in the What's New cache. Check Settings > Metadata."
        )
    return result


class Decision(TypedDict):
    owner_local_id: int | None
    external_id: str
    fingerprint: str


class LinkPreview(TypedDict):
    current: dict[str, object]
    candidate: dict[str, object]
    review: Decision


@dataclass(frozen=True)
class LinkChoice:
    local_id: int
    user_id: int
    external_id: str
    query: str | None = None
    parent_id: str | None = None
    release_revision: str | None = None
    edition_parent_id: str | None = None

    async def review(self, session: AsyncSession, reader: LocgDiscovery) -> LinkPreview:
        preview, _, _, _ = await self._review(session, reader)
        return preview

    async def _review(
        self, session: AsyncSession, reader: LocgDiscovery
    ) -> tuple[LinkPreview, str | None, SeriesHit | None, Publication | None]:
        slug = None
        hit = None
        edition = None
        parent_revision = None
        result: dict[str, object]
        event_local_id = self.local_id
        if self.edition_parent_id:
            series = await available_series(session, self.local_id)
            target = await locg_editions.target(session, self.local_id)
            if not target.issue:
                raise CatalogPreviewError("Review the standalone edition and its only issue again.")
            selection = reader.reviewed_edition(
                self.query or "", int(self.edition_parent_id), int(self.external_id)
            )
            if not selection.publication or selection.publication.variant_of:
                raise CatalogPreviewError("Select a primary edition, not a variant.")
            try:
                local_number = normalize_issue_number_text(target.issue.issue_number_text or "")
            except ValueError as exc:
                raise CatalogPreviewError("Check the local issue number before linking.") from exc
            if "#" in selection.title and selection.issues[0].text != local_number:
                raise CatalogPreviewError("The publication number does not match this issue.")
            event_local_id = target.issue.id
            result = edition_result(selection.series, selection.publication)
            revision = selection.revision
            current = series.current.model_dump(mode="json")
            current.update(
                issue_id=event_local_id,
                issue_number_text=target.issue.issue_number_text,
                series_type=target.kind.value,
                format_label=target.kind.ui_display_name,
                store_date=target.issue.store_date.isoformat() if target.issue.store_date else None,
            )
            claims = series.identities
        elif self.parent_id:
            issue, parent, parent_revision = await linked_parent(
                session, self.local_id, self.parent_id
            )
            if self.release_revision:
                cached = await cached_release_result(session, reader, parent, issue)
                if not cached or cached[0]["release_revision"] != self.release_revision:
                    raise CatalogPreviewError(
                        "The cached release changed or expired. Browse provider issues again."
                    )
                result, slug = cached
                revision = self.release_revision
                current = issue.current.model_dump(mode="json")
            else:
                options = await issue_options(session, reader, parent, issue, self.local_id)
                current, revision = options.current, options.revision
                row = next(
                    (item for item in options.publications if str(item.id) == self.external_id),
                    None,
                )
                if not row:
                    raise CatalogPreviewError("Browse LOCG again to review the exact publication.")
                result, slug = options.result(row), row.slug
                edition = row if row.format_label else None
            if not result or result["external_id"] != self.external_id:
                raise CatalogPreviewError("Browse LOCG again to review the exact numbered issue.")
            claims = issue.identities
        if self.parent_id or self.edition_parent_id:
            owner_query = select(IssueExternalIdentity.issue_id).where(
                IssueExternalIdentity.identity_namespace == IdentityNamespace.LOCG,
                IssueExternalIdentity.external_id == self.external_id,
            )
            event_query = (
                select(
                    IssueIdentityEvent.id,
                    IssueIdentityEvent.verification_state,
                    IssueIdentityEvent.request_json,
                    IssueIdentityEvent.request_fingerprint,
                )
                .where(
                    IssueIdentityEvent.issue_id == event_local_id,
                    IssueIdentityEvent.identity_namespace == IdentityNamespace.LOCG,
                    IssueIdentityEvent.external_id == self.external_id,
                )
                .order_by(IssueIdentityEvent.id.desc())
            )
        else:
            series = await available_series(session, self.local_id)
            if any(source.source == "locg" and source.edition_only for source in series.sources):
                raise CatalogPreviewError(
                    "Select an individual LOCG edition, not its parent series."
                )
            if self.release_revision:
                candidate = await release_series_candidate(
                    session, self.local_id, series, self.query or ""
                )
                if (
                    not candidate
                    or str(candidate[0].id) != self.external_id
                    or candidate[1] != self.release_revision
                ):
                    raise CatalogPreviewError(
                        "The cached What's New series changed. Search again before linking."
                    )
                hit, revision = candidate
            else:
                hit, revision = reader.link_series(self.query or "", int(self.external_id))
            result = series_result(hit)
            if self.release_revision:
                result["release_revision"] = revision
            current = series.current.model_dump(mode="json")
            claims = series.identities
            owner_query = select(SeriesExternalIdentity.series_id).where(
                SeriesExternalIdentity.identity_namespace == IdentityNamespace.LOCG,
                SeriesExternalIdentity.external_id == self.external_id,
            )
            event_query = (
                select(
                    SeriesIdentityEvent.id,
                    SeriesIdentityEvent.verification_state,
                    SeriesIdentityEvent.request_json,
                    SeriesIdentityEvent.request_fingerprint,
                )
                .where(
                    SeriesIdentityEvent.series_id == self.local_id,
                    SeriesIdentityEvent.identity_namespace == IdentityNamespace.LOCG,
                    SeriesIdentityEvent.external_id == self.external_id,
                )
                .order_by(SeriesIdentityEvent.id.desc())
            )
        owner = await session.scalar(owner_query)
        if owner and self.edition_parent_id:
            owner = await session.scalar(select(Issue.series_id).where(Issue.id == owner))
        last = (await session.execute(event_query.limit(1))).first()
        kind = (
            MetadataEntityKind.ISSUE
            if self.parent_id or self.edition_parent_id
            else MetadataEntityKind.SERIES
        )
        if last and (
            last.verification_state == IdentityVerificationState.CONFLICTED
            or (
                last.verification_state == IdentityVerificationState.REJECTED
                and not (
                    hashlib.sha256(last.request_json.encode()).hexdigest()
                    == last.request_fingerprint
                    and is_explicit_unlink(last.request_json, kind, event_local_id)
                )
            )
        ):
            raise CatalogPreviewError(
                "This LOCG match was rejected or disputed. Review its identity before linking."
            )
        fingerprint = hashlib.sha256(
            json.dumps(
                [
                    self.local_id,
                    self.user_id,
                    self.parent_id,
                    parent_revision,
                    revision,
                    current,
                    # Counts can arrive while the operator is comparing identities.
                    {k: v for k, v in result.items() if k != "issue_count"},
                    owner,
                    [claim.model_dump(mode="json") for claim in claims],
                    # A second unlink must invalidate the first relink preview.
                    (last.id, last.verification_state) if last else None,
                ],
                sort_keys=True,
            ).encode()
        ).hexdigest()
        return (
            LinkPreview(
                current=current,
                candidate=result,
                review=Decision(
                    owner_local_id=owner, external_id=self.external_id, fingerprint=fingerprint
                ),
            ),
            slug,
            hit,
            edition,
        )

    async def confirm(
        self, session: AsyncSession, reader: LocgDiscovery, fingerprint: str
    ) -> SeriesHit | None:
        async with metadata_write_scope(session):
            # Lock parent before child; no provider I/O inside this transaction.
            parent = None
            series_id = self.local_id
            if self.parent_id:
                found = await session.scalar(
                    select(Issue.series_id).where(Issue.id == self.local_id)
                )
                if found is None:
                    raise CatalogPreviewError("This issue is no longer available.")
                series_id = found
                parent = ExternalIdentityRef(
                    IdentityNamespace.LOCG, MetadataEntityKind.SERIES, self.parent_id
                )
            await session.scalar(select(Series.id).where(Series.id == series_id).with_for_update())
            if self.edition_parent_id:
                await session.execute(
                    select(Issue.id).where(Issue.series_id == series_id).limit(2).with_for_update()
                )
            if parent:
                await session.scalar(
                    select(Issue.id).where(Issue.id == self.local_id).with_for_update()
                )
            data, slug, hit, edition = await self._review(session, reader)
            review = data["review"]
            if review["owner_local_id"] is not None or not hmac.compare_digest(
                review["fingerprint"], fingerprint
            ):
                raise CatalogPreviewError(
                    "The match changed or is already linked. Review the LOCG result again."
                )
            if self.edition_parent_id:
                selection = reader.reviewed_edition(
                    self.query or "", int(self.edition_parent_id), int(self.external_id)
                )
                target = await locg_editions.target(session, series_id)
                if not target.issue or target.issue.id != data["current"]["issue_id"]:
                    raise CatalogPreviewError("The standalone issue changed. Review it again.")
                await record_edition_identity(session, target.issue, selection, self.user_id)
                return None
            request = locg_confirmation(
                self.user_id, fingerprint, self.local_id, int(self.external_id), parent
            )
            if parent:
                await confirm_locg_issue_selection(session, request)
                if edition:
                    link = await session.scalar(
                        select(IssueExternalIdentity).where(
                            IssueExternalIdentity.issue_id == self.local_id,
                            IssueExternalIdentity.identity_namespace == IdentityNamespace.LOCG,
                            IssueExternalIdentity.external_id == self.external_id,
                        )
                    )
                    if not link or not link.evidence_locator:
                        raise CatalogPreviewError("Review the LOCG edition again.")
                    link.evidence_locator = locg_editions.edition_locator(
                        link.evidence_locator, edition, None
                    )
                await remember_addresses(session, [(self.local_id, int(self.external_id), slug)])
            else:
                await confirm_locg_series_selection(session, request)
                assert hit is not None
                if self.release_revision:
                    await remember_series_address(session, self.local_id, hit)
                else:
                    await remember_selection(session, self.local_id, hit)
            return hit
