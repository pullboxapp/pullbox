"""Exact, server-owned issue lookup targets for the interactive series checkpoint."""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 - runtime Pydantic checkpoint
from typing import TYPE_CHECKING

from pydantic import BaseModel
from sqlalchemy import select

from pullbox.core.metadata_identity import MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.models.metadata_identity import IssueProviderObservation as Observation
from pullbox.providers.metadata.locg import SeriesHit
from pullbox.schemas.issue_metadata_links import PRICE_REVIEW_NOTICE, RATING_REVIEW_NOTICE
from pullbox.schemas.metadata_sources import SourceStatus
from pullbox.schemas.series_metadata_links import LookupFailure
from pullbox.services.locg_addresses import linked_address
from pullbox.services.series_metadata_links import SOURCE_LABELS

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.schemas.issue_metadata_links import IssueRefreshRead
    from pullbox.schemas.series_metadata_links import SeriesSyncStatus
    from pullbox.services.locg_budget import DetailTiming


type LinkKey = tuple[int, str, int]


class LookupTarget(BaseModel):
    issue_id: int
    number: str
    sources: dict[str, LinkKey]

    def matches(self, number: str, verified: dict[str, LinkKey]) -> bool:
        return self.number == number and all(
            verified.get(namespace(source)) == key for source, key in self.sources.items()
        )


class DeferredRead(BaseModel):
    """One provider's unfinished part of an issue, tied to the exact verified link."""

    issue_id: int
    number: str
    source: str
    link: LinkKey
    due: datetime
    reason: str
    attempts: int = 0

    def target(self) -> LookupTarget:
        return LookupTarget(
            issue_id=self.issue_id, number=self.number, sources={self.source: self.link}
        )

    @property
    def label(self) -> str:
        return "LOCG" if self.source == "locg" else SOURCE_LABELS[MetadataSource(self.source)]


def namespace(source: str) -> str:
    return "locg" if source == "locg" else MetadataSource(source).identity_namespace.value


async def links(db: AsyncSession, iid: int, parents: dict[str, str]) -> dict[str, LinkKey]:
    rows = await db.execute(
        select(Link.identity_namespace, Link.id, Link.external_id, Link.revision).where(
            Link.issue_id == iid,
            Link.verification_state == IdentityVerificationState.VERIFIED,
            Link.identity_namespace.in_(parents.keys()),
        )
    )
    return {str(ns): (key, external, revision) for ns, key, external, revision in rows}


def failures(
    result: IssueRefreshRead, number: str, timing: DetailTiming, verified: dict[str, LinkKey]
) -> tuple[list[LookupFailure], LookupTarget]:
    problems = []
    target = LookupTarget(issue_id=result.issue_id, number=number, sources={})
    for outcome, notice in zip(result.outcomes, result.notices, strict=False):
        source = outcome.source
        label = SOURCE_LABELS[source]
        retry = outcome.status in {SourceStatus.TIMEOUT, SourceStatus.UNAVAILABLE}
        if retry and (key := verified.get(source.identity_namespace.value)):
            target.sources[source.value] = key
        problems.append(
            LookupFailure(
                issue_id=result.issue_id,
                number=number,
                provider=label,
                external_id=verified[source.identity_namespace][1]
                if source.identity_namespace in verified
                else None,
                code=outcome.status.value,
                message=notice.removeprefix(f"{label}: "),
                retryable=source.value in target.sources,
            )
        )
    if result.rating_review:
        problems.append(
            LookupFailure(
                issue_id=result.issue_id,
                number=number,
                provider="Pullbox",
                code="rating_review",
                message=RATING_REVIEW_NOTICE,
            )
        )
    if result.price_review:
        problems.append(
            LookupFailure(
                issue_id=result.issue_id,
                number=number,
                provider="Pullbox",
                code="price_review",
                message=PRICE_REVIEW_NOTICE,
            )
        )
    if timing.failure:
        if (
            timing.failure in {"timeout", "unavailable", "unverified_response"}
            and "locg" in verified
        ):
            target.sources["locg"] = verified["locg"]
        message = {
            "timeout": "Issue details timed out. Try again later.",
            "unverified_response": "HTTP 200, but the returned details could not be verified.",
            "not_found": f"HTTP {timing.status}. Review the issue link.",
            "unverified_edition": "Could not verify this issue and edition. Review the link.",
            "invalid_response": "Unexpected response. Check LOCG status in Metadata settings.",
        }.get(timing.failure, result.notices[-1])
        problems.append(
            LookupFailure(
                issue_id=result.issue_id,
                number=number,
                provider="LOCG",
                external_id=verified["locg"][1] if "locg" in verified else None,
                code=timing.failure,
                message=message,
                retryable="locg" in target.sources,
            )
        )
    return problems, target


async def legacy_targets(
    db: AsyncSession, sid: int, parent: str, progress: SeriesSyncStatus, saved: datetime
) -> list[LookupTarget]:
    """Old runs kept only example numbers. Never guess a provider from a number alone."""
    numbers = progress.examples
    if (
        not numbers
        or progress.review != len(numbers)
        or len(numbers) != len(set(numbers))
        or not parent.isdecimal()
        or int(parent) <= 0
    ):
        return []
    series = SeriesHit(id=int(parent), title="LOCG")
    targets = []
    for number in numbers:
        # A duplicate designation, new link, or any saved comparison is ambiguous.
        ids = (
            await db.scalars(
                select(Issue.id)
                .where(Issue.series_id == sid, Issue.issue_number_text == number)
                .limit(2)
            )
        ).all()
        if len(ids) != 1:
            return []
        link = await db.scalar(
            select(Link).where(
                Link.issue_id == ids[0],
                Link.identity_namespace == "locg",
                Link.verification_state == IdentityVerificationState.VERIFIED,
                Link.updated_at <= saved,
                ~select(Observation.id)
                .where(Observation.identity_id == Link.id, Observation.source == "locg")
                .exists(),
            )
        )
        if not link or not linked_address(link.resource_url, series, number, link.external_id):
            return []
        targets.append(
            LookupTarget(
                issue_id=ids[0],
                number=number,
                sources={"locg": (link.id, link.external_id, link.revision)},
            )
        )
    return targets
