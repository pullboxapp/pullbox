"""Descriptive issue metadata can read, but never manage, library chapters."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from pullbox.schemas.metadata_issue_arcs import (
    ARC_LIST,
    ArcProjection,
    IssueArcEntry,
    comicinfo_arcs,
)

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.archive_metadata import ArchiveMetadataFiles
    from pullbox.services.archive_metadata_binding import ArchiveMetadataTarget
    from pullbox.services.archive_metadata_publication import ArchivePublicationPlan
    from pullbox.services.metadata_series_refresh_state import RefreshEntityState


def inherited_arcs(member: RefreshEntityState) -> tuple[IssueArcEntry, ...]:
    if not member.tracked_chapters or member.values.story_arcs or "story_arcs" in member.overrides:
        return ()
    if member.baseline and any(
        o.field == "story_arcs" and o.user_override for o in member.baseline.origins
    ):
        return ()
    try:
        return ARC_LIST.validate_python(
            [{"name": c.name, "position": c.position} for c in member.tracked_chapters]
        )
    except ValueError:
        # Never split a comma-bearing name or guess between duplicate chapters.
        return ()


def _desired(member: RefreshEntityState) -> ArcProjection | None:
    if inherited := inherited_arcs(member):
        return ArcProjection(entries=inherited, inherited=True)
    if member.values.story_arcs:
        return ArcProjection(entries=member.values.story_arcs, inherited=False)
    if member.baseline and any(
        o.field == "story_arcs" and o.user_override for o in member.baseline.origins
    ):
        return ArcProjection(entries=(), inherited=False)
    return None


def initial_arcs(member: RefreshEntityState, ci: Element, mi: Element) -> ArcProjection | None:
    if (
        ci.find("StoryArc") is not None
        or ci.find("StoryArcNumber") is not None
        or mi.find("Arcs") is not None
    ):
        return None
    desired = _desired(member)
    return desired if desired and desired.entries else None


def _matches(ci: Element, mi: Element, entries: tuple[IssueArcEntry, ...]) -> bool:
    from pullbox.services.archive_metadata_preservation import editor_arc_value

    return (editor_arc_value(ci, comicinfo=True) or ()) == comicinfo_arcs(entries) and (
        editor_arc_value(mi, comicinfo=False) or ()
    ) == entries


async def file_arcs(
    session: AsyncSession, target: ArchiveMetadataTarget, files: ArchiveMetadataFiles, *, sync: bool
) -> ArcProjection | None:
    from pullbox.services.acquisition_projection import prior_projection
    from pullbox.services.archive_metadata_preservation import preserved_roots
    from pullbox.services.archive_metadata_publication import verified_source_digest

    desired = _desired(target.binding.metadata.issues[0])
    if desired is None:
        return None
    ci, mi = await asyncio.to_thread(preserved_roots, files, allow_price_review=True)
    if (
        ci.find("StoryArc") is None
        and ci.find("StoryArcNumber") is None
        and mi.find("Arcs") is None
    ):
        return desired if sync and desired.entries else None
    # Only a receipt for these exact bytes authorizes replacing inherited tags.
    previous = await prior_projection(session, target)
    await session.commit()
    if not previous or not (prior := previous.arc_projection) or not prior.inherited:
        return None
    if not _matches(ci, mi, prior.entries):
        return None
    result = desired if sync else prior
    if (
        result.entries != prior.entries
        and await verified_source_digest(target) != previous.output_digest
    ):
        return None
    return result.model_copy(update={"previous": prior.entries})


def project_arcs(ci: Element, mi: Element, projection: ArcProjection) -> None:
    from pullbox.services.archive_metadata_preservation import (
        ArchiveMetadataRenderError,
        apply_reviewed_arcs,
    )

    if _matches(ci, mi, projection.entries):
        return
    if not _matches(ci, mi, projection.previous):
        raise ArchiveMetadataRenderError("library_value_conflict", "xml.StoryArc")
    apply_reviewed_arcs(ci, mi, projection.entries)


async def require_arc_proof(session: AsyncSession, plan: ArchivePublicationPlan) -> None:
    from pullbox.services.acquisition_projection import prior_projection
    from pullbox.services.archive_metadata_publication import ArchivePublicationError

    projection = plan.arc_projection
    if not projection:
        return
    if projection.previous:
        previous = await prior_projection(session, plan.target)
        if not (
            previous
            and previous.output_digest == plan.source_digest
            and previous.arc_projection
            and previous.arc_projection.inherited
            and previous.arc_projection.entries == projection.previous
        ):
            raise ArchivePublicationError("approval_changed")
    if plan.propagation_fields is not None and "story_arcs" not in plan.propagation_fields:
        if (
            not projection.previous
            or projection.entries != projection.previous
            or not projection.inherited
        ):
            raise ArchivePublicationError("approval_changed")
        return
    desired = _desired(plan.target.binding.metadata.issues[0])
    if (
        not desired
        or desired.entries != projection.entries
        or desired.inherited != projection.inherited
    ):
        raise ArchivePublicationError("approval_changed")
