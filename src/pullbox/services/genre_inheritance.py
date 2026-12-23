"""Project inherited genres for the editor and verified archive synchronization."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from pullbox.core.genres import normalize_genres
from pullbox.schemas.metadata_labels import GenreProjection
from pullbox.services.label_inheritance import can_inherit

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.archive_metadata import ArchiveMetadataFiles
    from pullbox.services.archive_metadata_binding import ArchiveMetadataTarget
    from pullbox.services.archive_metadata_publication import ArchivePublicationPlan
    from pullbox.services.metadata_series_refresh_state import SeriesRefreshState


def inherited_genres(state: SeriesRefreshState) -> GenreProjection | None:
    member = state.issues[0]
    if not can_inherit(member, "genres"):
        return None
    if state.series.values.genres:
        return GenreProjection(source="series", names=normalize_genres(state.series.values.genres))
    if member.story_genres:
        return GenreProjection(source="stories", names=member.story_genres)
    return None


def _projection(state: SeriesRefreshState, *, previously_inherited: bool) -> GenreProjection | None:
    inherited = inherited_genres(state)
    if inherited or not previously_inherited:
        return inherited
    explicit = state.issues[0].values.genres
    return GenreProjection(source="issue" if explicit else "clear", names=explicit)


async def file_genres(
    session: AsyncSession, target: ArchiveMetadataTarget, files: ArchiveMetadataFiles, *, sync: bool
) -> GenreProjection | None:
    from pullbox.services.archive_metadata_preservation import embedded_labels, preserved_roots
    from pullbox.services.archive_metadata_publication import verified_source_digest
    from pullbox.services.managed_appearance_sync import last_managed_write

    state = target.binding.metadata
    ci, mi = await asyncio.to_thread(preserved_roots, files, allow_price_review=True)
    if ci.find("Genre") is None and mi.find("Genres") is None:
        return inherited_genres(state) if sync else None
    # Matching text alone is not provenance. Never adopt an existing native list.
    previous = await last_managed_write(session, target)
    await session.commit()
    if not previous or not (prior := previous.genre_projection) or not prior.names:
        return None
    if prior.source not in {"series", "stories"}:
        return None
    if (
        embedded_labels(ci, "Genre") != prior.names
        or embedded_labels(mi, "Genres/Genre") != prior.names
    ):
        return None
    desired = _projection(state, previously_inherited=True) if sync else prior
    assert desired is not None
    if (
        desired.names != prior.names
        and await verified_source_digest(target) != previous.output_digest
    ):
        return None
    return desired.model_copy(update={"previous": prior.names})


async def require_genre_proof(session: AsyncSession, plan: ArchivePublicationPlan) -> None:
    from pullbox.services.archive_metadata_publication import ArchivePublicationError
    from pullbox.services.managed_appearance_sync import last_managed_write

    projection = plan.genre_projection
    if not projection:
        return
    if projection.previous:
        previous = await last_managed_write(session, plan.target)
        if not (
            previous
            and previous.output_digest == plan.source_digest
            and previous.genre_projection
            and previous.genre_projection.names == projection.previous
            and previous.genre_projection.source in {"series", "stories"}
        ):
            raise ArchivePublicationError("approval_changed")
    if plan.propagation_fields is not None and "genres" not in plan.propagation_fields:
        if not projection.previous or projection.names != projection.previous:
            raise ArchivePublicationError("approval_changed")
        return
    state = plan.target.binding.metadata
    desired = _projection(state, previously_inherited=bool(projection.previous))
    if not desired or desired.names != projection.names or desired.source != projection.source:
        raise ArchivePublicationError("approval_changed")
