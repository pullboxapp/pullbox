"""Corroborate a descriptive title difference, not a new provider link."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.core.edition_evidence import title_key
from pullbox.core.metadata_identity import IdentityNamespace as Namespace
from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.core.metadata_identity_state import IdentityVerificationState as State
from pullbox.core.publication import normalize
from pullbox.models import Issue, Publisher
from pullbox.models.metadata_identity import IssueExternalIdentity, IssueIdentityEvent
from pullbox.services.gcd_unnumbered import _binding, _conflicting_codes, is_gcd_unnumbered
from pullbox.services.issue_upc_matching import linked_codes
from pullbox.services.metadata_baselines import load_metadata_baseline
from pullbox.services.publisher_registry import publisher_names

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models import Series
    from pullbox.providers.base import IssueMetadata, SeriesMetadata
    from pullbox.providers.metadata.gcd_local import GcdLocalSource
    from pullbox.schemas.metadata_sources import ProviderSeriesRead
    from pullbox.services.publication_evidence import SeriesEvidence


@dataclass(frozen=True)
class EditionProof:
    """Included in the signed preview so a replacement witness invalidates Apply."""

    issue_id: int
    revision: int
    comicvine_id: str
    gcd_id: str
    title: str
    publisher: str
    store_date: str
    series_links: tuple[tuple[int, str, int], ...]
    links: tuple[tuple[int, int], ...]

    async def comparison_reason(
        self, db: AsyncSession, publisher: str | None, issue_count: int | None = None
    ) -> str:
        if issue_count is not None and issue_count != 1:
            return "The provider does not list a single issue for this edition."
        if not publisher or not (await publisher_names(db)).same(self.publisher, publisher):
            return "The publisher is missing or differs from the verified edition."
        return ""


def _descriptive(library: str, provider: str, issue_title: str | None, linked: bool) -> bool:
    # Some catalogs repeat the subject as a prefix before the complete book title.
    prefix, sep, rest = provider.partition(":")
    if sep and title_key(rest) == title_key(library):
        subject = title_key(prefix)
        return bool(subject and f" {subject} " in f" {title_key(library)} ")
    # A shortened subtitle needs the exact linked issue and its full subtitle.
    _, sep, subtitle = library.partition(":")
    stem = title_key(provider)
    if not (
        linked
        and sep
        and issue_title
        and title_key(issue_title) == title_key(subtitle)
        and len(stem.split()) >= 2
        and title_key(library).startswith(stem + " ")
    ):
        return False
    suffix = title_key(library)[len(stem) :].strip()
    return not re.search(
        r"\d|\b(?:book|vol|volume|edition|printing|variant|part|deluxe|facsimile)\b", suffix
    ) and normalize(title=library) == normalize(title=provider)


async def verify(
    db: AsyncSession,
    series: Series,
    data: SeriesEvidence,
    catalog: GcdLocalSource,
    profile: ProviderSeriesRead,
    peer: SeriesMetadata,
    comic: IssueMetadata,
) -> EditionProof | None:
    iid = data.sole_issue_id
    year = series.year_start
    if not iid or iid in data.reviewed or not year:
        return None
    claims = data.claims[iid]
    linked = claims.get(Namespace.GCD)
    issue = await db.get(Issue, iid)
    if (
        not issue
        or issue.series_id != series.id
        or issue.effective_issue_number_text != "1"
        or not issue.store_date
        or not profile.publisher
        or not peer.publisher
        or profile.issue_count != 1
        or peer.issue_count != 1
        or peer.year_start != year
        or comic.series_provider_id != peer.provider_id
        or comic.provider_id != claims[Namespace.COMICVINE].external_id
        or (comic.issue_number_text or str(comic.issue_number)) not in {"1", "1.0"}
        or not _descriptive(series.title, profile.title, comic.title, linked is not None)
    ):
        return None
    sale = issue.store_date
    if (not linked or comic.store_date) and comic.store_date != sale.isoformat():
        return None
    publisher = await db.scalar(select(Publisher.name).where(Publisher.id == series.publisher_id))
    names = await publisher_names(db)
    if (
        not publisher
        or not names.same(publisher, profile.publisher)
        or not names.same(publisher, peer.publisher)
    ):
        return None
    saved = await load_metadata_baseline(db, Kind.ISSUE, iid)
    if (
        not saved
        or saved.snapshot.values.store_date != sale
        or saved.snapshot.values.issue_number_text != "1"
        or {ref.namespace: ref.external_id for ref in saved.snapshot.identities}
        != {ns: claim.external_id for ns, claim in claims.items()}
    ):
        return None
    candidate = await catalog.unnumbered_issue_id(
        profile.external_id, year, store_date=sale, automatic=True
    )
    if not candidate or (linked and linked.external_id != candidate):
        return None
    # Do not borrow evidence from a stale, rejected, unlinked or already owned issue.
    if not linked and (
        await db.scalar(
            select(IssueExternalIdentity.id).where(
                IssueExternalIdentity.identity_namespace == Namespace.GCD,
                (IssueExternalIdentity.issue_id == iid)
                | (IssueExternalIdentity.external_id == candidate),
            )
        )
        or await db.scalar(
            select(IssueIdentityEvent.id).where(
                IssueIdentityEvent.issue_id == iid,
                IssueIdentityEvent.identity_namespace == Namespace.GCD,
                IssueIdentityEvent.external_id == candidate,
                IssueIdentityEvent.verification_state.in_([State.REJECTED, State.CONFLICTED]),
            )
        )
    ):
        return None
    row = (await catalog.issue(candidate)).data
    if (
        not row
        or row.source != Source.GCD_LOCAL
        or not is_gcd_unnumbered(row)
        or row.external_id != candidate
        or row.series_external_id != profile.external_id
        or row.store_date != sale
        or row.gcd_store_date_unverified
        or (row.edition_printing and row.edition_printing.base_printing is False)
        or any(
            ref.entity_kind != Kind.ISSUE
            or (ref.namespace in claims and claims[ref.namespace].external_id != ref.external_id)
            for ref in row.cross_identities
        )
    ):
        return None
    values = saved.snapshot.values
    codes = await linked_codes(db, series.id, {iid: "1"}, include_locg=True, edition=data.edition)
    bindings = {
        _binding(value)
        for value in (
            profile.publication_choices.get("binding"),
            series.series_type.value,
            issue.issue_type.value,
            values.edition_format,
            comic.title,
        )
    } - {None}
    if len(bindings) > 1 or _conflicting_codes(values, row, row, tuple(codes[iid])):
        return None
    return EditionProof(
        iid,
        saved.revision,
        comic.provider_id,
        candidate,
        profile.title,
        profile.publisher,
        sale.isoformat(),
        tuple(sorted(data.links.values())),
        tuple(sorted((c.id, c.revision) for c in claims.values())),
    )
