"""Inheritance receipts for new copies staged before a library binding exists."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

# Pydantic needs the identity and projection types for subprocess and recovery data.
from pullbox.core.metadata_identity import ExternalIdentityRef  # noqa: TC001
from pullbox.models.library import LibraryFile
from pullbox.schemas.metadata_issue_arcs import ArcProjection  # noqa: TC001
from pullbox.schemas.metadata_labels import GenreProjection  # noqa: TC001

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.archive_metadata_binding import ArchiveMetadataTarget
    from pullbox.services.archive_metadata_publication import ArchivePublicationPlan
    from pullbox.services.metadata_series_refresh_state import SeriesRefreshState


class InitialProjection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    genre_projection: GenreProjection | None = None
    arc_projection: ArcProjection | None = None


class _Receipt(InitialProjection):
    file_id: int
    root_id: int
    path: str
    issue_id: int
    series_id: int
    issue_number: str | None
    series_identities: tuple[ExternalIdentityRef, ...]
    issue_identities: tuple[ExternalIdentityRef, ...]
    output_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


def initial_projection(state: SeriesRefreshState, ci: Element, mi: Element) -> InitialProjection:
    from pullbox.services.arc_inheritance import initial_arcs
    from pullbox.services.genre_inheritance import inherited_genres

    return InitialProjection(
        genre_projection=inherited_genres(state)
        if ci.find("Genre") is None and mi.find("Genres") is None
        else None,
        arc_projection=initial_arcs(state.issues[0], ci, mi),
    )


def record_projection(
    file: LibraryFile, state: SeriesRefreshState, digest: str, projected: InitialProjection
) -> None:
    snapshot = dict(file.naming_snapshot or {})
    snapshot.pop("initial_projection", None)
    if projected.genre_projection or projected.arc_projection:
        if len(state.issues) != 1 or file.issue_id != state.issues[0].local_id:
            raise ValueError("A projected comic must belong to its verified issue.")
        member = state.issues[0]
        receipt = _Receipt(
            **projected.model_dump(),
            file_id=file.id,
            root_id=file.library_root_id,
            path=file.file_path,
            issue_id=file.issue_id,
            series_id=state.series.local_id,
            issue_number=member.values.issue_number_text,
            series_identities=state.series.identities,
            issue_identities=member.identities,
            output_digest=digest,
        )
        snapshot["initial_projection"] = receipt.model_dump(mode="json")
    file.naming_snapshot = snapshot


async def prior_projection(
    session: AsyncSession, target: ArchiveMetadataTarget
) -> ArchivePublicationPlan | _Receipt | None:
    """A finalized publication supersedes the initial proof, never infer it from text."""
    from pullbox.services.managed_appearance_sync import last_managed_write

    if previous := await last_managed_write(session, target):
        return previous
    binding = target.binding
    snapshot = await session.scalar(
        select(LibraryFile.naming_snapshot).where(LibraryFile.id == binding.library_file_id)
    )
    if not isinstance(snapshot, dict) or "initial_projection" not in snapshot:
        return None
    try:
        receipt = _Receipt.model_validate(snapshot["initial_projection"])
    except ValueError:
        return None
    if (
        receipt.file_id != binding.library_file_id
        or receipt.root_id != binding.library_root_id
        or receipt.path != str(target.path)
        or len(binding.metadata.issues) != 1
        or receipt.issue_id != binding.metadata.issues[0].local_id
        or receipt.series_id != binding.metadata.series.local_id
        or receipt.issue_number != binding.metadata.issues[0].values.issue_number_text
        or not set(receipt.series_identities) <= set(binding.metadata.series.identities)
        or not set(receipt.issue_identities) <= set(binding.metadata.issues[0].identities)
    ):
        return None
    return receipt
