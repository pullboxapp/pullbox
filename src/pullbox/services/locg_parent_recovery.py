"""Find one verified publication that can identify its parent's page."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.models import Issue
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.models.metadata_identity import IssueProviderObservation
from pullbox.providers.metadata.locg import Publication, SeriesHit
from pullbox.services.editor_observations import Binding
from pullbox.services.locg_addresses import linked_address
from pullbox.services.locg_cache import peek_details
from pullbox.services.locg_editions import LOCG, VERIFIED, Edition
from pullbox.services.locg_issue_editor import verified_observation


class Witness(BaseModel, frozen=True):
    series: int
    issue: int
    identity: int
    revision: int
    external_id: str
    number: str
    slug: str


@dataclass(frozen=True)
class Candidate:
    proof: Witness
    parent: SeriesHit
    binding: Binding
    publication: Publication
    cached_slug: str | None


async def _cached(db: AsyncSession, parent: int, page: dict[str, Candidate]) -> Candidate | None:
    # Look across the batch before spending a request on an uncached first issue.
    details = await peek_details(
        db,
        parent,
        {key: (item.proof.number, item.binding) for key, item in page.items()},
        datetime.now(UTC),
        require_binding=frozenset(page),
    )
    for key, item in page.items():
        if key in details and (slug := details[key][1].parent_slug):
            return replace(item, cached_slug=slug)
    return None


async def candidate(
    db: AsyncSession,
    hit: SeriesHit,
    series_id: int,
    identity: int,
    revision: int,
    edition: Edition | None,
    *,
    expected: Witness | None = None,
) -> Candidate | None:
    """Prefer a bound comparison. Otherwise use the first exact, primary issue URL."""
    query = (
        select(Link, Issue.issue_number_text, IssueProviderObservation)
        .join(Issue, Issue.id == Link.issue_id)
        .outerjoin(
            IssueProviderObservation,
            (IssueProviderObservation.identity_id == Link.id)
            & (IssueProviderObservation.source == "locg")
            & (
                IssueProviderObservation.values_json["detail"]["parent_slug"]
                .as_string()
                .is_not(None)
            ),
        )
        .where(
            Issue.series_id == series_id,
            Link.identity_namespace == LOCG,
            Link.verification_state == VERIFIED,
        )
        .order_by(Issue.issue_number, Issue.id)
    )
    if edition:
        query = query.where(Link.id == edition.identity_id, Link.issue_id == edition.issue_id)
    if expected:
        query = query.where(Link.id == expected.identity)
    first = None
    parent = str(hit.id)
    rows = await db.stream(query.execution_options(yield_per=50))
    try:
        async for chunk in rows.partitions(50):
            page = {}
            for link, text, saved in chunk:
                if not text:
                    continue
                found = _publication(hit, series_id, identity, revision, edition, link, text)
                if not found or (expected and expected != found.proof):
                    continue
                if saved and not edition:
                    observed = verified_observation(
                        saved, found.binding, link.external_id, parent, found.proof.number
                    )
                    if observed and observed[1].parent_slug:
                        return replace(found, cached_slug=observed[1].parent_slug)
                first = first or found
                page[link.external_id] = found
            if cached := await _cached(db, hit.id, page):
                return cached
    finally:
        await rows.close()
    return first


def _publication(
    hit: SeriesHit,
    series_id: int,
    identity: int,
    revision: int,
    edition: Edition | None,
    link: Link,
    text: str,
) -> Candidate | None:
    try:
        number = normalize_issue_number_text(text)
        if edition:
            if not edition.publication or not edition.publication.slug:
                return None
            pub: Publication | None = edition.address(edition.publication, number)
            binding = edition.binding
        else:
            pub = linked_address(link.resource_url, hit, number, link.external_id)
            binding = Binding(link.id, link.revision, identity, revision)
    except ValueError:
        return None
    if not pub or not pub.slug or str(pub.id) != link.external_id:
        return None
    proof = Witness(
        series=series_id,
        issue=link.issue_id,
        identity=link.id,
        revision=link.revision,
        external_id=link.external_id,
        number=number,
        slug=pub.slug,
    )
    return Candidate(proof, hit, binding, pub, None)
