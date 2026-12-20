"""Standalone books own a LOCG publication, never the catalog containing it."""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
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
)
from pullbox.schemas.metadata_issue_links import ProviderIssueLink
from pullbox.services.editor_observations import Binding

LOCG = IdentityNamespace.LOCG
VERIFIED = IdentityVerificationState.VERIFIED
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

    @property
    def can_link(self) -> bool:
        return not self.edition and (self.issue is not None or self.kind not in EDITION_ONLY)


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


async def _legacy_publication(db: AsyncSession, parent: int, key: str) -> Publication | None:
    # Before address retention, Add Series only saved the exact IDs. The matching
    # discovery row is an address hint, never authority to establish a new link.
    data = await db.scalar(
        select(Entry.payload).where(
            Entry.provider_name == "locg",
            Entry.cache_kind == "locg-search-v1",
            Entry.cache_key == f"editions:{parent}",
        )
    )
    if data:
        try:
            page = PublicationPage.model_validate_json(json.dumps(data))
        except ValueError:
            return None
        if page.series_id == parent:
            return next((r for r in page.items if str(r.id) == key and r.format_label), None)
    return None


async def _verified(db: AsyncSession, link: Link) -> Edition | None:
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
            or data.get("action") != "confirm"
            or data.get("evidence_kind") != "user_selection"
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
            row = await _legacy_publication(db, int(parent_id), link.external_id)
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
                load_only(Issue.id, Issue.issue_type, Issue.issue_number_text, Issue.store_date)
            )
            .outerjoin(Link, (Link.issue_id == Issue.id) & (Link.identity_namespace == LOCG))
            .where(Issue.series_id == sid)
            .limit(2)
        )
    ).all()
    if len(rows) != 1:
        return Target(kind)
    issue, link = rows[0]
    if kind == SeriesType.STANDARD or (
        kind == SeriesType.VOLUME
        and issue.issue_type
        in (IssueType.TPB, IssueType.HC, IssueType.OMNIBUS, IssueType.DELUXE, IssueType.COMPENDIUM)
    ):
        # Older imports sometimes only classified the publication, not its folder.
        if issue.issue_type in (None, IssueType.ISSUE):
            return Target(kind)
        kind = {
            IssueType.HC: SeriesType.HARDCOVER,
            IssueType.GN: SeriesType.GRAPHIC_NOVEL,
            IssueType.OGN: SeriesType.GRAPHIC_NOVEL,
        }.get(issue.issue_type) or SeriesType(issue.issue_type.value)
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


async def reviewed_printing(
    db: AsyncSession, series: Series, link: Link, parent_id: str
) -> Edition | None:
    """A linked catalog remains the parent; only the sole issue owns this printing."""
    if link.verification_state != VERIFIED or '"edition"' not in (link.evidence_locator or ""):
        return None
    book = (await target(db, series.id, kind=series.series_type)).edition
    if not book or book.legacy or book.identity_id != link.id or book.parent_id != parent_id:
        return None
    return book
