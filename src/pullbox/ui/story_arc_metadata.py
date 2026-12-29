"""Read-only metadata for Story Arc headings and registry publisher labels."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import select

from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models.issue import Issue
from pullbox.models.publisher import Publisher
from pullbox.models.series import Series
from pullbox.models.story_arc import IssueStoryArc
from pullbox.schemas.metadata_sources import MetadataDomain
from pullbox.services.metadata_assembly import FieldPriority
from pullbox.services.metadata_baselines import load_metadata_baselines
from pullbox.services.metadata_provider_pages import provider_page
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.publisher_registry import publisher_names
from pullbox.services.story_arc_linked_sources import KIND, LABELS, arc_identities
from pullbox.services.story_arc_membership_policy import resolved_chapter_filter

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.story_arc import StoryArc


@dataclass(frozen=True, slots=True)
class ArcProvider:
    label: str
    external_id: str
    url: str | None


async def heading_provider(session: AsyncSession, arc: StoryArc) -> ArcProvider | None:
    """Prefer a verified public page; never turn a saved URL alone into a link."""
    linked = {
        name: link
        for name, link in (await arc_identities(session, arc)).items()
        if link.state is IdentityVerificationState.VERIFIED and name in LABELS
    }
    policies = None
    providers = list(linked)
    if len(providers) > 1:
        policies = await read_source_policies(session)
        priority = FieldPriority(policies)
        providers.sort(
            key=lambda name: min(
                (
                    priority.rank(source, MetadataDomain.STORY_ARCS)
                    for source in priority.registered
                    if source.identity_namespace == name
                ),
                default=(1003, False, name),
            )
        )
    first = None
    for name in providers:
        link = linked[name]
        url = await provider_page(
            session,
            "story_arc",
            name,
            link.external_id,
            link.state,
            link.source_url,
            policies=policies,
        )
        candidate = ArcProvider(LABELS[name], link.external_id, url)
        if url:
            return candidate
        first = first or candidate
    return first


@dataclass(frozen=True, slots=True)
class ArcPublishers:
    arc: str | None
    series: str | None = None

    @property
    def display(self) -> str | None:
        return self.arc or self.series


async def arc_publishers(
    session: AsyncSession, saved: dict[int, str | None]
) -> dict[int, ArcPublishers]:
    """Use series evidence only when every chapter resolves and the publishers agree."""
    if not saved:
        return {}
    try:
        baselines = await load_metadata_baselines(session, KIND, set(saved))
        names = await publisher_names(session)
    except ValueError:
        # A damaged baseline could hide an intentional blank.
        structlog.get_logger(__name__).warning(
            "story_arc_publisher_unavailable", arc_ids=list(saved)
        )
        return {aid: ArcPublishers(name) for aid, name in saved.items()}

    # Keep a null row for missing or unresolved chapters, even on another page.
    rows = await session.execute(
        select(IssueStoryArc.story_arc_id, Publisher.name)
        .outerjoin(Issue, (Issue.id == IssueStoryArc.issue_id) & resolved_chapter_filter())
        .outerjoin(Series, Series.id == Issue.series_id)
        .outerjoin(Publisher, Publisher.id == Series.publisher_id)
        .where(IssueStoryArc.story_arc_id.in_(saved))
        .distinct()
    )
    evidence: dict[int, set[str | None]] = {}
    for arc_id, name in rows:
        evidence.setdefault(arc_id, set()).add(names.split(name)[0] if name else None)

    result = {}
    for aid, current in saved.items():
        baseline = baselines.get(aid)
        if baseline and (
            baseline.snapshot.values.publisher != current
            or any(o.field == "publisher" and o.user_override for o in baseline.snapshot.origins)
        ):
            result[aid] = ArcPublishers(current)
            continue
        candidates = evidence.get(aid, set())
        consensus = next(iter(candidates)) if len(candidates) == 1 else None
        display = names.split(current)[0] if current else None
        if display and consensus and names.same(display, consensus):
            consensus = None
        result[aid] = ArcPublishers(display, consensus)
    return result
