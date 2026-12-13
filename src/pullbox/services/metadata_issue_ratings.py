"""Accepted issue community scores, separate from content and release ratings."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from itertools import batched

from sqlalchemy import delete, insert, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import IssueRating
from pullbox.schemas.metadata_snapshot import MetadataSnapshot


@dataclass(frozen=True)
class SavedRating:
    source: str
    hundredths: int
    votes: int | None
    observed_at: datetime

    @property
    def score(self) -> str:
        return str(Decimal(self.hundredths) / 100)


def accepted_rating(snapshot: MetadataSnapshot | None) -> SavedRating | None:
    if snapshot is None or snapshot.values.community_rating is None:
        return None
    for origin in snapshot.origins:
        if origin.field == "community_rating" and (origin.user_override or origin.provider_managed):
            return SavedRating(
                origin.copied_from or "custom",
                int(Decimal(snapshot.values.community_rating) * 100),
                origin.rating_count,
                origin.observed_at,
            )
    return None


async def write_ratings(session: AsyncSession, changes: dict[int, SavedRating | None]) -> None:
    if not changes:
        return
    # Only one score is current. Keep other source observations, never a history
    # of manual edits, and never automatically select an older score on clear.
    row = IssueRating
    ids = list(changes)
    await session.execute(delete(row).where(row.issue_id.in_(ids), row.source == "custom"))
    selected = [(issue, score) for issue, score in changes.items() if score is not None]
    if selected:
        keys = [(issue, score.source) for issue, score in selected]
        await session.execute(delete(row).where(tuple_(row.issue_id, row.source).in_(keys)))
    await session.execute(
        update(row).where(row.issue_id.in_(ids), row.selected.is_(True)).values(selected=False)
    )
    if selected:
        await session.execute(
            insert(row),
            [
                dict(
                    issue_id=issue,
                    source=score.source,
                    score_hundredths=score.hundredths,
                    scale_max=5,
                    vote_count=score.votes,
                    observed_at=score.observed_at,
                    selected=True,
                )
                for issue, score in selected
            ],
        )


async def read_ratings(session: AsyncSession, issue_ids: list[int]) -> dict[int, SavedRating]:
    row = IssueRating
    results: dict[int, SavedRating] = {}
    for chunk in batched(issue_ids, 500):
        query = select(
            row.issue_id, row.source, row.score_hundredths, row.vote_count, row.observed_at
        ).where(row.issue_id.in_(chunk), row.selected.is_(True))
        for issue, source, score, votes, observed_at in await session.execute(query):
            results[issue] = SavedRating(source, score, votes, observed_at)
    return results
