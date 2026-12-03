"""Resolve the current chapter and its immediate neighbors in saved arc order."""

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.issue_numbers import format_issue_number
from pullbox.core.page_sources import SUPPORTED_READER_FORMATS
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile
from pullbox.models.series import Series
from pullbox.models.story_arc import IssueStoryArc, StoryArc, StoryArcResolutionState


@dataclass(frozen=True, slots=True)
class ArcNeighbor:
    entry_id: int
    issue_id: int | None
    label: str
    title: str | None
    gap: str | None


@dataclass(frozen=True, slots=True)
class ArcReaderOrder:
    name: str
    entry_id: int
    position: int
    total: int
    previous: ArcNeighbor | None
    next: ArcNeighbor | None
    previous_available: ArcNeighbor | None
    next_available: ArcNeighbor | None


async def reader_arc_exists(session: AsyncSession, arc_id: int) -> bool:
    """An archived arc still has a reading order; a removed membership does not delete it."""
    return await session.scalar(select(StoryArc.id).where(StoryArc.id == arc_id)) is not None


async def list_reader_arcs(session: AsyncSession, issue_id: int) -> Sequence[tuple[int, int, str]]:
    """Return only confirmed memberships for this issue, including archived arcs."""
    result = await session.execute(
        select(StoryArc.id, IssueStoryArc.id, StoryArc.name)
        .join(IssueStoryArc, IssueStoryArc.story_arc_id == StoryArc.id)
        .where(
            IssueStoryArc.issue_id == issue_id,
            IssueStoryArc.resolution_state == StoryArcResolutionState.RESOLVED,
        )
        .order_by(StoryArc.normalized_name, StoryArc.id)
    )
    return result.tuples().all()


async def load_arc_reader_order(
    session: AsyncSession, arc_id: int, issue_id: int, entry_id: int | None
) -> ArcReaderOrder | None:
    member = IssueStoryArc
    order = (member.sequence_number, member.source_ordinal, member.id)
    # Rank all memberships (including missing chapters), not just the current table page.
    ranked = (
        select(
            member.id,
            member.sequence_number,
            member.source_ordinal,
            member.issue_id,
            member.resolution_state,
            func.row_number().over(order_by=order).label("position"),
            func.count().over().label("total"),
            func.lag(member.id).over(order_by=order).label("prev_id"),
            func.lead(member.id).over(order_by=order).label("next_id"),
        )
        .where(member.story_arc_id == arc_id)
        .subquery()
    )
    anchor = (
        select(ranked, StoryArc.name)
        .join_from(ranked, StoryArc, StoryArc.id == arc_id)
        .where(
            ranked.c.issue_id == issue_id,
            ranked.c.resolution_state == StoryArcResolutionState.RESOLVED,
        )
    )
    if entry_id is not None:
        anchor = anchor.where(ranked.c.id == entry_id)
    current = (await session.execute(anchor)).one_or_none()
    if current is None:
        return None
    neighbors: dict[int, ArcNeighbor] = {}
    ids = [key for key in (current.prev_id, current.next_id) if key is not None]
    if ids:
        has_file = (
            select(LibraryFile.id)
            .where(
                LibraryFile.issue_id == Issue.id,
                LibraryFile.file_format.in_(SUPPORTED_READER_FORMATS),
            )
            .exists()
        )
        rows = await session.execute(
            select(
                member.id,
                member.issue_id,
                member.resolution_state,
                member.source_issue_title,
                member.source_series_name,
                member.source_issue_number_text,
                Issue.issue_number,
                Issue.issue_number_text,
                Issue.title,
                Issue.status,
                Series.title.label("series_title"),
                has_file.label("has_file"),
                select(LibraryFile.file_format)
                .where(LibraryFile.issue_id == Issue.id)
                .order_by(LibraryFile.id)
                .limit(1)
                .scalar_subquery()
                .label("registered_format"),
            )
            .outerjoin(Issue, Issue.id == member.issue_id)
            .outerjoin(Series, Series.id == Issue.series_id)
            .where(member.story_arc_id == arc_id, member.id.in_(ids))
        )
        for row in rows:
            matched = (
                row.resolution_state == StoryArcResolutionState.RESOLVED
                and row.issue_id is not None
            )
            if matched:
                number = row.issue_number_text or format_issue_number(row.issue_number)
                label = f"{row.series_title} #{number}"
                gap = (
                    None
                    if row.status == IssueStatus.OWNED and row.has_file
                    else f"{label} has no readable library file."
                )
                if row.status == IssueStatus.OWNED and not row.has_file and row.registered_format:
                    fmt = row.registered_format.value.upper()
                    gap = f"{label} is in {fmt} format, which the reader does not support."
            elif row.source_issue_number_text == "[nn]":
                label = row.source_issue_title or row.source_series_name or "This entry"
                reason = (
                    "marked skipped in this story arc"
                    if row.resolution_state == StoryArcResolutionState.SKIPPED
                    else "with no confirmed issue match"
                )
                gap = f"{label} is an unnumbered chapter {reason}."
            else:
                label = (
                    row.source_issue_title
                    or " ".join(
                        filter(
                            None,
                            (
                                row.source_series_name,
                                f"#{row.source_issue_number_text}"
                                if row.source_issue_number_text
                                else None,
                            ),
                        )
                    )
                    or "This entry"
                )
                gap = f"{label} has no confirmed issue match."
            neighbors[row.id] = ArcNeighbor(
                row.id, row.issue_id if matched else None, label, row.title, gap
            )
        if len(neighbors) != len(ids):
            return None
    previous, following = neighbors.get(current.prev_id), neighbors.get(current.next_id)
    key = (current.sequence_number, current.source_ordinal, current.id)
    return ArcReaderOrder(
        current.name,
        current.id,
        current.position,
        current.total,
        previous,
        following,
        await _nearest_readable(session, arc_id, key, backwards=True)
        if previous and previous.gap
        else None,
        await _nearest_readable(session, arc_id, key, backwards=False)
        if following and following.gap
        else None,
    )


async def _nearest_readable(
    session: AsyncSession, arc_id: int, key: tuple[int, int, int], *, backwards: bool
) -> ArcNeighbor | None:
    """Seek from the anchor in saved order; never open archives or load an entire arc."""
    member = IssueStoryArc
    order = (member.sequence_number, member.source_ordinal, member.id)
    cursor = tuple_(*order)
    row = (
        await session.execute(
            select(
                member.id,
                Issue.id.label("issue_id"),
                Issue.issue_number,
                Issue.issue_number_text,
                Issue.title,
                Series.title.label("series_title"),
            )
            .join(Issue, Issue.id == member.issue_id)
            .join(Series, Series.id == Issue.series_id)
            .where(
                member.story_arc_id == arc_id,
                cursor < tuple_(*key) if backwards else cursor > tuple_(*key),
                member.resolution_state == StoryArcResolutionState.RESOLVED,
                Issue.status == IssueStatus.OWNED,
                select(LibraryFile.id)
                .where(
                    LibraryFile.issue_id == Issue.id,
                    LibraryFile.file_format.in_(SUPPORTED_READER_FORMATS),
                )
                .exists(),
            )
            .order_by(*(col.desc() if backwards else col.asc() for col in order))
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return None
    number = row.issue_number_text or format_issue_number(row.issue_number)
    return ArcNeighbor(row.id, row.issue_id, f"{row.series_title} #{number}", row.title, None)
