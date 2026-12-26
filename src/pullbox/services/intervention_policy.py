"""Recheck a queued suggestion against current library state before a new download."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import exists, select, update

from pullbox.core.release_parser import parse_release_title
from pullbox.models.blocklist import BlocklistEntry, normalize_release_title
from pullbox.models.direct_acquisition import DirectAcquisitionAttempt, DirectAcquisitionState
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.services.blocklist_service import BlocklistService, rejected_titles
from pullbox.services.search_targets import active_issue_download
from pullbox.services.submission_guard import replacement_identity

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class InterventionConflictError(RuntimeError):
    """An actionable, user-safe reason why the pending action cannot proceed."""


class InterventionSubmissionError(RuntimeError):
    """A recorded submission failure, distinct from a skipped decision."""


async def check_approval(
    session: AsyncSession,
    pending: PendingMatch,
    *,
    attempt: DirectAcquisitionAttempt | None = None,
    serialize: bool = False,
    reconnecting: int | None = None,
) -> None:
    titles = {pending.release_title}
    if attempt is not None:
        raw = (attempt.candidate_snapshot or {}).get("raw_title")
        if isinstance(raw, str) and raw.strip():
            titles.add(raw)
    await check_download_target(
        session,
        pending.issue_id,
        titles,
        pending=pending,
        serialize=serialize,
        attempt=attempt,
        reconnecting=reconnecting,
    )


async def check_download_target(
    session: AsyncSession,
    issue_id: int,
    titles: set[str],
    *,
    pending: PendingMatch | None = None,
    attempt: DirectAcquisitionAttempt | None = None,
    serialize: bool = True,
    reconnecting: int | None = None,
    retry: bool = False,
    replacement: str | None = None,
) -> None:
    if serialize:
        # Serialize final admission on both PostgreSQL and SQLite, never during provider lookup.
        await session.execute(
            update(Issue).where(Issue.id == issue_id).values(updated_at=Issue.updated_at)
        )
    normalized = {normalize_release_title(title) for title in titles}
    # Read scalar columns rather than trusting the ORM identity map from page load.
    direct = exists().where(
        DirectAcquisitionAttempt.issue_id == Issue.id,
        DirectAcquisitionAttempt.id != (attempt.id if attempt else None),
        DirectAcquisitionAttempt.state.in_(
            (
                DirectAcquisitionState.RESOLVING,
                DirectAcquisitionState.PLANNED,
                DirectAcquisitionState.QUEUED,
                DirectAcquisitionState.DOWNLOADING,
                DirectAcquisitionState.VALIDATING,
                DirectAcquisitionState.POST_PROCESSING,
                DirectAcquisitionState.RETRY_PENDING,
                DirectAcquisitionState.PAUSED,
            )
        ),
    )
    query = select(
        Issue.status,
        Issue.manual_skip,
        exists().where(LibraryFile.issue_id == Issue.id),
        active_issue_download(excluding=reconnecting) | direct,
        exists().where(BlocklistEntry.release_title_normalized.in_(normalized)),
    ).where(Issue.id == issue_id)
    if pending is not None:
        query = query.join(PendingMatch, PendingMatch.issue_id == Issue.id).where(
            PendingMatch.id == pending.id,
            PendingMatch.status == PendingMatchStatus.PENDING,
            PendingMatch.release_title == pending.release_title,
            PendingMatch.download_url == pending.download_url,
        )
    row = (await session.execute(query)).one_or_none()
    if row is None:
        raise InterventionConflictError(
            "This review changed. Refresh Intervention before trying again."
        )
    status, manual_skip, owned, active, blocked = row
    if replacement is not None:
        if not owned or await replacement_identity(session, issue_id) != replacement:
            raise InterventionConflictError("The original library file changed. Review Downloads.")
    elif owned or status == IssueStatus.OWNED:
        raise InterventionConflictError(
            "This issue is already owned. Use Find Alternative to replace it."
        )
    if active or (status == IssueStatus.DOWNLOADING and not retry):
        raise InterventionConflictError(
            "This issue already has a download. Check Downloads before retrying."
        )
    eligible = {IssueStatus.WANTED, IssueStatus.SKIPPED}
    if retry:
        eligible.add(IssueStatus.DOWNLOADING)
    if replacement is not None:
        eligible.add(IssueStatus.OWNED)
    if manual_skip or status not in eligible:
        raise InterventionConflictError(
            "This issue was skipped or is no longer eligible. Check Issue Details."
        )

    if blocked:
        raise InterventionConflictError(
            "This release is blocklisted. Review the Blocklist before retrying."
        )
    rejected = await session.scalars(rejected_titles(issue_id))
    if any(normalize_release_title(title) in normalized for title in rejected):
        raise InterventionConflictError(
            "This match was rejected for this issue. Review Intervention History."
        )
    groups = await BlocklistService.get_blocked_groups(session)
    if not groups:
        return
    for title in titles:
        parsed = parse_release_title(title)
        if parsed and BlocklistService.is_group_blocked(parsed.scan_group, groups):
            raise InterventionConflictError(
                "This release group is blocked. Check your search settings."
            )
