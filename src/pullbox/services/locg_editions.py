"""Standalone books own a LOCG publication, never the catalog containing it."""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import batched

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.type_semantics import TypeFamily, series_type_family
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueType
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.models.metadata_identity import IssueIdentityEvent as Event
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.models.series import SeriesType
from pullbox.providers.metadata.locg import (
    EditionDetail,
    Publication,
    PublicationPage,
    SeriesHit,
    volume_format,
    volume_number,
)
from pullbox.schemas.metadata_issue_links import ProviderIssueLink
from pullbox.services.editor_observations import Binding
from pullbox.services.publication_classification import record_locg_issue

LOCG = IdentityNamespace.LOCG
VERIFIED = IdentityVerificationState.VERIFIED
EDITION_TYPES = {
    "Annual": SeriesType.ANNUAL,
    "Trade paperback": SeriesType.TPB,
    "Hardcover": SeriesType.HARDCOVER,
    "Omnibus": SeriesType.OMNIBUS,
    "Compendium": SeriesType.COMPENDIUM,
    "Deluxe": SeriesType.DELUXE,
    "Graphic novel": SeriesType.GRAPHIC_NOVEL,
    "Volume": SeriesType.VOLUME,
}
EDITION_ONLY = frozenset(
    {
        SeriesType.ANNUAL,
        SeriesType.TPB,
        SeriesType.HARDCOVER,
        SeriesType.OMNIBUS,
        SeriesType.COMPENDIUM,
        SeriesType.DELUXE,
    }
)


@dataclass(frozen=True)
class Edition:
    issue_id: int
    external_id: str
    parent_id: str
    identity_id: int
    revision: int
    event_id: int
    checked: datetime
    legacy: bool = field(compare=False)
    publication: Publication | None = field(compare=False)
    publisher: str | None = field(compare=False)
    url: str | None = field(compare=False)

    @property
    def binding(self) -> Binding:
        # No SeriesExternalIdentity exists. Include the confirmation event so
        # SQLite row-ID reuse after an unlink cannot revive an earlier response.
        return Binding(self.identity_id, self.revision, parent_revision=self.event_id)

    @property
    def proof(self) -> tuple[IdentityNamespace, str, int]:
        return LOCG, f"edition:{self.external_id}", self.event_id

    @property
    def profile(self) -> SeriesHit | None:
        if not self.publication:
            return None
        return SeriesHit(
            id=int(self.external_id),
            title=self.publication.title,
            year=self.publication.year,
            publisher=self.publisher,
        )

    def address(self, row: Publication, number: str) -> EditionDetail:
        if str(row.id) != self.external_id or row.variant_of:
            raise ValueError("The verified edition changed.")
        return EditionDetail(
            id=row.id,
            title=row.title,
            slug=row.slug,
            parent_id=int(self.parent_id),
            local_number=number,
        )

    async def retain_address(self, db: AsyncSession, row: Publication) -> None:
        if not self.legacy or not row.slug or row.variant_of or str(row.id) != self.external_id:
            return
        link = await db.scalar(
            select(Link)
            .where(
                Link.id == self.identity_id,
                Link.issue_id == self.issue_id,
                Link.revision == self.revision,
                Link.identity_namespace == LOCG,
                Link.external_id == self.external_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        if link and await _verified(db, link) == self and link.evidence_locator:
            link.evidence_locator = edition_locator(link.evidence_locator, row, self.publisher)
            link.resource_url = f"https://leagueofcomicgeeks.com/comic/{row.id}/{row.slug}"


@dataclass(frozen=True)
class Target:
    kind: SeriesType
    issue: Issue | None = None
    edition: Edition | None = None
    collected: bool = False

    @property
    def accepts_volumes(self) -> bool:
        # Older Comic Vine imports can have a generic series and issue type.
        return self.collected or self.kind == SeriesType.STANDARD

    @property
    def edition_only(self) -> bool:
        return not self.collected and self.kind in EDITION_ONLY

    @property
    def can_link(self) -> bool:
        return not self.edition and (self.issue is not None or not self.edition_only)


def collected_series(kind: SeriesType, count: int) -> bool:
    return count > 1 and series_type_family(kind) == TypeFamily.COLLECTION


def volume_type(row: Publication) -> SeriesType:
    return EDITION_TYPES[volume_format(row) or "Volume"]


def edition_locator(request: str, row: Publication, publisher: str | None) -> str:
    """Keep reviewed address and title after discovery expires, separate from the event."""
    return json.dumps(
        {
            **json.loads(request),
            "edition": {
                "publication": {
                    **row.model_dump(mode="json"),
                    "slug": row.slug,
                    "cover_id": row.cover_id,
                },
                "publisher": publisher,
            },
        },
        sort_keys=True,
    )


async def _legacy_publications(
    db: AsyncSession, parents: set[str]
) -> dict[tuple[str, str], Publication]:
    # Before address retention, Add Series only saved the exact IDs. The matching
    # discovery row is an address hint, never authority to establish a new link.
    if not parents:
        return {}
    rows = await db.execute(
        select(Entry.cache_key, Entry.payload).where(
            Entry.provider_name == "locg",
            Entry.cache_kind == "locg-search-v1",
            Entry.cache_key.in_([f"editions:{parent}" for parent in parents]),
        )
    )
    addresses: dict[tuple[str, str], Publication] = {}
    for cache_key, data in rows:
        try:
            page = PublicationPage.model_validate_json(json.dumps(data))
        except ValueError:
            continue
        if cache_key == f"editions:{page.series_id}":
            for row in page.items:
                if row.format_label:
                    addresses.setdefault((str(page.series_id), str(row.id)), row)
    return addresses


async def remember_volumes(db: AsyncSession, rows: Mapping[int, Publication]) -> None:
    """Keep the verified publication title for detail lookups after catalog expiry."""
    for group in batched(rows, 200):
        links = await db.scalars(
            select(Link).where(
                Link.issue_id.in_(group),
                Link.identity_namespace == LOCG,
                Link.verification_state == VERIFIED,
            )
        )
        for link in links:
            row = rows[link.issue_id]
            if (
                link.external_id != str(row.id)
                or not link.evidence_locator
                or not volume_number(row)
            ):
                raise ValueError("The confirmed LOCG volume changed.")
            link.evidence_locator = edition_locator(link.evidence_locator, row, None)
            await record_locg_issue(db, link, row)
        # Refresh immediately reloads identities with populate_existing, even
        # in sessions with autoflush disabled. Keep the write in its transaction.
        await db.flush()


async def _verified(db: AsyncSession, link: Link, *, volume: bool = False) -> Edition | None:
    if link.verification_state != VERIFIED:
        return None
    event = await db.scalar(
        select(Event)
        .where(
            Event.issue_id == link.issue_id,
            Event.identity_namespace == LOCG,
            Event.external_id == link.external_id,
        )
        .order_by(Event.id.desc())
        .limit(1)
    )
    book = _confirmed_edition(link, event, volume=volume)
    if book and book.legacy:
        rows = await _legacy_publications(db, {book.parent_id})
        return _legacy_address(book, link, rows)
    return book


def _legacy_address(book: Edition, link: Link, rows: dict[tuple[str, str], Publication]) -> Edition:
    row = rows.get((book.parent_id, book.external_id))
    url = book.url
    if row and row.slug and not link.resource_url:
        url = ProviderIssueLink.page(
            LOCG, book.external_id, f"https://leagueofcomicgeeks.com/comic/{row.id}/{row.slug}"
        )
    return replace(book, publication=row, url=url)


def _confirmed_edition(link: Link, event: Event | None, *, volume: bool = False) -> Edition | None:
    if (
        not event
        or event.verification_state != VERIFIED
        or (hashlib.sha256(event.request_json.encode()).hexdigest() != event.request_fingerprint)
    ):
        return None
    try:
        data = json.loads(link.evidence_locator or "{}")
        if not isinstance(data, dict):
            return None
        details = data.pop("edition", None)
        parent = data["parent_identity"]
        parent_id = parent["external_id"]
        if (
            data != json.loads(event.request_json)
            or not (
                (data.get("action") == "confirm" and data.get("evidence_kind") == "user_selection")
                or (
                    volume
                    and data.get("action") == "verify"
                    and data.get("evidence_kind") == "provider_result"
                    and data.get("origin")
                    == {"record_kind": "locg_catalog", "record_id": int(parent_id)}
                )
            )
            or data.get("local_id") != link.issue_id
            or data.get("identity")
            != {"namespace": "locg", "entity_kind": "issue", "external_id": link.external_id}
            or parent != {"namespace": "locg", "entity_kind": "series", "external_id": parent_id}
            or any(
                str(int(key)) != key or not 0 < int(key) < 2**63
                for key in (parent_id, link.external_id)
            )
        ):
            return None
        publisher = None
        row: Publication | None
        if details:
            row = Publication.model_validate_json(json.dumps(details["publication"]))
            if str(row.id) != link.external_id or row.variant_of:
                return None
            publisher = SeriesHit(
                id=int(parent_id), title=row.title, publisher=details["publisher"]
            ).publisher
        else:
            row = None
    except (KeyError, ValueError, TypeError):
        return None
    url = link.resource_url
    if not url and row and row.slug:
        url = f"https://leagueofcomicgeeks.com/comic/{row.id}/{row.slug}"
    return Edition(
        link.issue_id,
        link.external_id,
        parent_id,
        link.id,
        link.revision,
        event.id,
        event.created_at,
        details is None,
        row,
        publisher,
        ProviderIssueLink.page(LOCG, link.external_id, url),
    )


def _edition_kind(kind: SeriesType, issue_type: IssueType | None) -> SeriesType | None:
    if kind == SeriesType.STANDARD or (
        kind == SeriesType.VOLUME
        and issue_type
        in (IssueType.TPB, IssueType.HC, IssueType.OMNIBUS, IssueType.DELUXE, IssueType.COMPENDIUM)
    ):
        # Older imports sometimes only classified the publication, not its folder.
        if issue_type is None or issue_type == IssueType.ISSUE:
            return None
        return {
            IssueType.HC: SeriesType.HARDCOVER,
            IssueType.GN: SeriesType.GRAPHIC_NOVEL,
            IssueType.OGN: SeriesType.GRAPHIC_NOVEL,
        }.get(issue_type) or SeriesType(issue_type.value)
    return kind


async def target(db: AsyncSession, sid: int, *, kind: SeriesType | None = None) -> Target:
    kind = (
        kind
        or await db.scalar(select(Series.series_type).where(Series.id == sid))
        or SeriesType.STANDARD
    )
    rows = (
        await db.execute(
            select(Issue, Link)
            .options(
                load_only(
                    Issue.id,
                    Issue.series_id,
                    Issue.issue_type,
                    Issue.issue_number_text,
                    Issue.store_date,
                )
            )
            .outerjoin(Link, (Link.issue_id == Issue.id) & (Link.identity_namespace == LOCG))
            .where(Issue.series_id == sid)
            .limit(2)
        )
    ).all()
    if len(rows) != 1:
        return Target(kind, collected=collected_series(kind, len(rows)))
    issue, link = rows[0]
    standalone = _edition_kind(kind, issue.issue_type)
    if standalone is None:
        return Target(kind)
    kind = standalone
    if link is None:
        return Target(kind, issue)
    verified = await _verified(db, link)
    if (
        verified
        and verified.legacy
        and (
            kind not in EDITION_ONLY
            or await db.scalar(select(Series.metadata_source).where(Series.id == sid)) != "locg"
        )
    ):
        # A leftover numbered-issue selection isn't an Add Series edition.
        return Target(kind)
    return Target(kind, edition=verified)


async def linked_edition(db: AsyncSession, sid: int) -> Edition | None:
    if await db.scalar(
        select(SeriesExternalIdentity.id).where(
            SeriesExternalIdentity.series_id == sid,
            SeriesExternalIdentity.identity_namespace == LOCG,
        )
    ):
        return None
    return (await target(db, sid)).edition


async def linked_editions(db: AsyncSession, series_ids: tuple[int, ...]) -> dict[int, Edition]:
    """Resolve a catalog batch with the same proof as linked_edition."""
    # Count every issue before filtering for a LOCG identity. A partially
    # linked run is not a standalone publication.
    singletons = (
        select(Issue.series_id)
        .where(Issue.series_id.in_(series_ids))
        .group_by(Issue.series_id)
        .having(func.count() == 1)
    )
    claimed = select(SeriesExternalIdentity.id).where(
        SeriesExternalIdentity.series_id == Series.id,
        SeriesExternalIdentity.identity_namespace == LOCG,
    )
    # Do not filter by verification state here: a newer rejection supersedes
    # an earlier confirmation, even if the old fingerprint still checks out.
    latest = (
        select(Event.id)
        .where(
            Event.issue_id == Link.issue_id,
            Event.identity_namespace == LOCG,
            Event.external_id == Link.external_id,
        )
        .order_by(Event.id.desc())
        .limit(1)
        .correlate(Link)
        .scalar_subquery()
    )
    rows = await db.execute(
        select(Series.id, Series.series_type, Series.metadata_source, Issue.issue_type, Link, Event)
        .select_from(Series)
        .join(Issue, Issue.series_id == Series.id)
        .join(Link, Link.issue_id == Issue.id)
        .join(Event, Event.id == latest)
        .where(
            Series.id.in_(singletons),
            ~claimed.exists(),
            Link.identity_namespace == LOCG,
            Link.verification_state == VERIFIED,
        )
    )
    books: dict[int, Edition] = {}
    legacy: dict[int, Link] = {}
    for sid, kind, source, issue_type, link, event in rows:
        standalone = _edition_kind(kind, issue_type)
        if standalone is None or not (book := _confirmed_edition(link, event)):
            continue
        if book.legacy:
            if standalone not in EDITION_ONLY or source != "locg":
                continue
            legacy[sid] = link
        books[sid] = book
    if legacy:
        addresses = await _legacy_publications(db, {books[sid].parent_id for sid in legacy})
        for sid, link in legacy.items():
            books[sid] = _legacy_address(books[sid], link, addresses)
    return books


async def reviewed_printing(
    db: AsyncSession, series: Series, link: Link, parent_id: str, number: str | None
) -> Edition | None:
    """A linked catalog remains the parent; each issue owns its exact printing."""
    if link.verification_state != VERIFIED or '"edition"' not in (link.evidence_locator or ""):
        return None
    current = await target(db, series.id, kind=series.series_type)
    book = await _verified(db, link, volume=True) if current.accepts_volumes else current.edition
    if not book or book.legacy or book.identity_id != link.id or book.parent_id != parent_id:
        return None
    if current.accepts_volumes and (
        not book.publication or not number or volume_number(book.publication) != number
    ):
        return None
    return book
