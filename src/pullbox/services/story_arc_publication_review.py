"""Preview a saved Metron snapshot without refreshing the catalog or touching files."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import select, update

from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcLifecycle,
    StoryArcPlacement,
    StoryArcPlacementOwnership,
    StoryArcSourceKind,
)
from pullbox.models.story_arc_sync import StoryArcSyncWork, StoryArcSyncWorkState
from pullbox.schemas.metadata_sources import ProviderIssueRead, ProviderSeriesRead
from pullbox.services.metron_publication_order import publication_issues
from pullbox.services.story_arc_service import (
    StoryArcConflictError,
    StoryArcService,
    StoryArcValidationError,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class ChapterMove:
    member_id: int
    title: str
    old: int
    new: int


@dataclass(frozen=True)
class PublicationReview:
    moves: tuple[ChapterMove, ...]
    revision: int
    fingerprint: str
    fixed: int
    blocked: str

    @property
    def changes(self) -> tuple[ChapterMove, ...]:
        return tuple(row for row in self.moves if row.old != row.new)


def _hash(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


async def preview_publication_order(session: AsyncSession, arc: StoryArc) -> PublicationReview:
    catalog = (arc.diagnostics or {}).get("provider_catalog")
    snapshot = catalog.get("snapshot") if isinstance(catalog, dict) else None
    if (
        not isinstance(catalog, dict)
        or not isinstance(snapshot, dict)
        or snapshot.get("source") != "metron_api"
    ):
        raise StoryArcValidationError("Publication order is available for Metron story arcs only.")
    try:
        evidence = snapshot["source_evidence"]
        issues = [ProviderIssueRead.model_validate(row) for row in evidence["issues"]]
        parents = [ProviderSeriesRead.model_validate(row) for row in evidence["series"]]
        records: tuple[ProviderIssueRead | ProviderSeriesRead, ...] = (*issues, *parents)
        if (
            snapshot.get("membership_complete") is not True
            or snapshot["provider_id"] != evidence["arc"]["external_id"]
            or snapshot.get("issue_provider_ids") != [row.external_id for row in issues]
            or len({row.external_id for row in issues}) != len(issues)
            or len({row.external_id for row in parents}) != len(parents)
            or any(
                row.source != MetadataSource.METRON_API
                or row.identity_namespace != IdentityNamespace.METRON
                for row in records
            )
            or _hash(snapshot) != catalog["snapshot_fingerprint"]
        ):
            raise ValueError
        sorted_rows = publication_issues(issues, parents)
    except (TypeError, KeyError, ValueError) as exc:
        raise StoryArcValidationError(
            "The saved Metron member data is incomplete. "
            "Check for provider updates before previewing the order."
        ) from exc
    order = {row.external_id: (i, row.series_external_id) for i, row in enumerate(sorted_rows)}
    members = await StoryArcService().list_memberships(session, arc.id)
    eligible: dict[int, int] = {}
    for member in members:
        key = member.source_issue_id
        if (
            member.source_kind == StoryArcSourceKind.PROVIDER
            and (member.evidence or {}).get("provider") == "metron"
            and member.source_arc_id == snapshot["provider_id"]
            and key is not None
            and key in order
        ):
            rank, parent = order[key]
            if member.source_series_id != parent or rank in eligible:
                raise StoryArcValidationError(
                    "The saved chapter identities disagree. Review the issue matches first."
                )
            eligible[rank] = member.id
    proposed = iter(eligible[key] for key in sorted(eligible))
    by_id = {m.id: m for m in members}
    matched = set(eligible.values())
    moves = []
    for i, original in enumerate(members, 1):
        local = next(proposed) if original.id in matched else original.id
        member = by_id[local]
        title = member.source_series_name or "Chapter"
        moves.append(
            ChapterMove(
                local,
                f"{title} #{member.source_issue_number_text or '?'}",
                member.sequence_number,
                i,
            )
        )
    blocked = await order_block(session, arc, members)
    fingerprint = _hash(
        (
            arc.id,
            arc.revision,
            catalog["snapshot_fingerprint"],
            [(m.member_id, m.old, m.new) for m in moves],
        )
    )
    return PublicationReview(
        tuple(moves), arc.revision, fingerprint, len(members) - len(matched), blocked
    )


async def order_block(
    session: AsyncSession, arc: StoryArc, members: Sequence[IssueStoryArc]
) -> str:
    blocked = ""
    member_ids = select(IssueStoryArc.id).where(IssueStoryArc.story_arc_id == arc.id)
    if arc.lifecycle != StoryArcLifecycle.ACTIVE:
        blocked = "Archived arcs cannot be reordered."
    elif any(m.sequence_number != i for i, m in enumerate(members, 1)):
        blocked = "The chapter numbers have gaps or duplicates. Review their reading order first."
    elif await session.scalar(
        select(StoryArcPlacement.id)
        .where(
            StoryArcPlacement.issue_story_arc_id.in_(member_ids),
            StoryArcPlacement.ownership == StoryArcPlacementOwnership.MANAGED,
        )
        .limit(1)
    ):
        blocked = (
            "This arc has managed copies or links. "
            "Use the reading-order arrows to move chapters with their files."
        )
    elif await session.scalar(
        select(StoryArcSyncWork.id)
        .where(
            StoryArcSyncWork.issue_story_arc_id.in_(member_ids),
            StoryArcSyncWork.state.in_(
                (
                    StoryArcSyncWorkState.QUEUED,
                    StoryArcSyncWorkState.RETRY_WAIT,
                    StoryArcSyncWorkState.RUNNING,
                )
            ),
        )
        .limit(1)
    ):
        blocked = (
            "Arc files are being synchronized. Preview the order again after that work finishes."
        )
    return blocked


async def apply_publication_order(
    session: AsyncSession, arc_id: int, revision: int, fingerprint: str
) -> None:
    # Serialize confirmation against a newer edit, then reconstruct the entire
    # proposal on the server. The form supplies no issue IDs or positions.
    locked = await session.scalar(
        update(StoryArc)
        .where(
            StoryArc.id == arc_id,
            StoryArc.revision == revision,
            StoryArc.lifecycle == StoryArcLifecycle.ACTIVE,
        )
        .values(revision=StoryArc.revision)
        .returning(StoryArc.id)
    )
    arc = (
        await session.get(StoryArc, arc_id, populate_existing=True) if locked is not None else None
    )
    if arc is None:
        raise StoryArcConflictError("The arc changed. Preview its current order again.")
    review = await preview_publication_order(session, arc)
    if (
        review.blocked
        or review.fingerprint != fingerprint
        or all(m.old == m.new for m in review.moves)
    ):
        raise StoryArcConflictError(
            review.blocked or "The order changed. Preview its current order again."
        )
    await StoryArcService().reorder_memberships(
        session,
        arc_id,
        ordered_membership_ids=[m.member_id for m in review.moves],
        expected_revision=revision,
    )
