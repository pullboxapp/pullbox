"""Durable acquisition decisions. History itself is disposable."""

from hashlib import sha256

from sqlalchemy import String, cast, delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models.blocklist import normalize_release_title
from pullbox.models.direct_acquisition import DirectAcquisitionAttempt, DirectAcquisitionState
from pullbox.models.pending_match import InterventionDecision, PendingMatch, PendingMatchStatus


def _title_key(title: str) -> str:
    return sha256(normalize_release_title(title).encode()).hexdigest()


async def reject_title(session: AsyncSession, match: PendingMatch) -> None:
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    await session.execute(
        insert(InterventionDecision)
        .values(
            issue_id=match.issue_id,
            release_title=match.release_title,
            title_key=_title_key(match.release_title),
        )
        .on_conflict_do_nothing(index_elements=["issue_id", "title_key"])
    )


async def undo_rejection(session: AsyncSession, decision_id: int) -> int | None:
    """Allow future reviews. Never revive an old request, route or attempt."""
    deleted = (
        await session.execute(
            delete(InterventionDecision)
            .where(
                InterventionDecision.id == decision_id, InterventionDecision.title_key.is_not(None)
            )
            .returning(InterventionDecision.issue_id, InterventionDecision.title_key)
        )
    ).one_or_none()
    if deleted is None:
        return None
    # A retained history row also occupies the unique (issue, download URL) slot.
    # Retire only the locator, keeping the original comparison and outcome intact.
    matches = await session.scalars(
        select(PendingMatch).where(
            PendingMatch.issue_id == deleted.issue_id,
            PendingMatch.status == PendingMatchStatus.REJECTED,
            PendingMatch.match_details["resolution_reason"].as_string() == "match_rejected",
        )
    )
    for match in matches:
        if _title_key(match.release_title) == deleted.title_key:
            match.download_url = f"pullbox-history://rejected/{match.id}"
    await session.flush()
    return int(deleted.issue_id)


async def preserve_closed_attempts(session: AsyncSession, pending_id: int | None = None) -> None:
    """Retain only exact closed attempts still in Intervention, including legacy replans."""
    attempt = DirectAcquisitionAttempt
    closed = (
        select(attempt.issue_id, attempt.id)
        .join(
            PendingMatch,
            (PendingMatch.issue_id == attempt.issue_id)
            & (
                PendingMatch.match_details["direct_attempt_id"].as_string()
                == cast(attempt.id, String)
            ),
        )
        .where(
            attempt.state == DirectAcquisitionState.INTERVENTION,
            PendingMatch.status != PendingMatchStatus.PENDING,
        )
    )
    if pending_id is not None:
        closed = closed.where(PendingMatch.id == pending_id)
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    await session.execute(
        insert(InterventionDecision)
        .from_select(["issue_id", "direct_attempt_id"], closed)
        .on_conflict_do_nothing(index_elements=["direct_attempt_id"])
    )
