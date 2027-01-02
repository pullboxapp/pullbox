"""Stage a verified saved-library match, without selecting or importing a file."""

from typing import Any, cast

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from pullbox.core.exceptions import ValidationError
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportJob,
    ImportJobLog,
)
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.series import Series
from pullbox.schemas.api_imports import ImportReview, MatchBlock, ReviewRequest
from pullbox.services.api_catalog import issue_summaries, series_summaries
from pullbox.services.import_edition_review import library_editions
from pullbox.services.import_editions import edition_observations
from pullbox.services.import_library_selection import (
    choose_library_series,
    library_selection_context,
    library_series_identity,
)
from pullbox.services.import_metron_matching import file_metron_evidence
from pullbox.services.import_native_issue_choices import (
    assign_native_issue,
    native_issue_choice,
    native_review_context,
)
from pullbox.services.import_placement_edition import disagreement, file_facts, target_facts
from pullbox.services.import_review_scope import sign_review_scope


def _blocked() -> ValidationError:
    return ValidationError("Review the saved library match again.")


def series_block(parent: ImportedSeries, series: Series) -> MatchBlock | None:
    if parent.cv_id is not None and parent.cv_id != series.comicvine_id:
        return "series_identity_conflict"
    return None


def has_library_copy() -> ColumnElement[bool]:
    return (
        select(LibraryFile.id)
        .where((LibraryFile.issue_id == Issue.id) | (LibraryFile.copy_issue_id == Issue.id))
        .exists()
    )


async def unavailable(
    session: AsyncSession, file: ImportedFile, issues: list[Issue]
) -> dict[int, MatchBlock]:
    """Report holds, including another staged file claiming the same issue by either ID."""
    competing = (
        select(ImportedFile.id)
        .where(
            ImportedFile.import_job_id == file.import_job_id,
            ImportedFile.id != file.id,
            or_(
                ImportedFile.matched_issue_id == Issue.id,
                ImportedFile.matched_issue_cv_id == Issue.comicvine_id,
            ),
        )
        .exists()
    )
    result: dict[int, MatchBlock] = {}
    rows = await session.execute(
        select(Issue.id, Issue.status, has_library_copy(), competing).where(
            Issue.id.in_([i.id for i in issues])
        )
    )
    for iid, status, owned, claimed in rows:
        if owned or status == IssueStatus.OWNED:
            result[iid] = "owned"
        elif status == IssueStatus.DOWNLOADING:
            result[iid] = "downloading"
        elif claimed:
            result[iid] = "competing_file"
    return result


def issue_block(
    file: ImportedFile, issue: Issue, eligible: bool, observations: list[dict[str, Any]]
) -> MatchBlock | None:
    if not eligible:
        evidence = file_metron_evidence(file)
        if evidence is None:
            return "source_evidence_missing"
        if evidence.get("problems"):
            return "source_evidence_conflict"
        number = evidence.get("number")
        if (
            number is not None
            and normalize_issue_number_text(number) != issue.effective_issue_number_text
        ):
            return "issue_number_conflict"
        return "issue_identity_conflict"
    target = target_facts(issue.issue_type.value, issue.title, observations)
    source = (file.diagnostics.get("source_metadata") or {}).get("publication_evidence")
    reason = disagreement(target, file_facts(source))
    if reason in ("edition_binding_conflict", "edition_volume_conflict", "edition_format_conflict"):
        return cast("MatchBlock", reason)
    if reason:
        return "source_evidence_conflict"
    return None


async def _target_series(session: AsyncSession, series_id: int, lock: bool) -> Series:
    series = await session.get(Series, series_id, with_for_update=lock)
    if series is None:
        raise _blocked()
    if lock:
        await session.execute(
            select(SeriesExternalIdentity.id)
            .where(SeriesExternalIdentity.series_id == series.id)
            .with_for_update()
        )
    return series


async def prepare_series(
    session: AsyncSession,
    job: ImportJob,
    library_series_id: int,
    review: ImportReview,
    actor: int,
    *,
    lock: bool,
    follow_up: bool,
) -> dict[str, Any]:
    if not review.series or not review.affected_files:
        raise _blocked()
    series = await _target_series(session, library_series_id, lock)
    _, parent, scope = await library_selection_context(
        session, job.id, review.series.id, actor, follow_up=follow_up
    )
    if series_block(parent, series):
        raise _blocked()
    identity = await library_series_identity(session, series)
    review.target_series = (await series_summaries(session, [series]))[0]
    return {**scope, "target": identity, "title": series.title, "year": series.year_start}


async def prepare(
    session: AsyncSession,
    job: ImportJob,
    request: ReviewRequest,
    review: ImportReview,
    actor: int,
    *,
    lock: bool,
) -> dict[str, Any]:
    """Build the same identity proof as browser review; only its digest leaves this service."""
    if request.library_series_id:
        return await prepare_series(
            session, job, request.library_series_id, review, actor, lock=lock, follow_up=False
        )

    if not request.library_issue_id:
        raise _blocked()
    return await prepare_issue(
        session, job, request.library_issue_id, review, actor, lock=lock, follow_up=False
    )


async def prepare_issue(
    session: AsyncSession,
    job: ImportJob,
    library_issue_id: int,
    review: ImportReview,
    actor: int,
    *,
    lock: bool,
    follow_up: bool,
) -> dict[str, Any]:
    if (
        not review.series
        or not review.series.library_series_id
        or not review.file
        or review.affected_files != 1
    ):
        raise _blocked()
    # Reuse the execution ownership checks, including additional digital copies.
    from pullbox.services.api_import_execution import library_targets

    series = await _target_series(session, review.series.library_series_id, lock)
    issue = await session.get(Issue, library_issue_id, with_for_update=lock)
    if not issue or issue.series_id != series.id:
        raise _blocked()
    if lock:
        await session.execute(
            select(IssueExternalIdentity.id)
            .where(IssueExternalIdentity.issue_id == issue.id)
            .with_for_update()
        )
    await library_targets(session, set(), {issue.id: (series.id, issue.comicvine_id)}, lock=lock)
    _, parent, file, _, _ = await native_review_context(
        session, job.id, review.file.id, follow_up=follow_up
    )
    if follow_up and series_block(parent, series):
        raise _blocked()
    if await unavailable(session, file, [issue]):
        raise _blocked()
    edition = (await library_editions(session, [issue]))[issue.id]
    choice = await native_issue_choice(
        session, job, parent, file, series, issue, actor, edition=edition
    )
    facts = await edition_observations(session, {issue.id})
    if edition.owned or issue_block(file, issue, choice.eligible, facts.get(issue.id, [])):
        raise _blocked()
    review.target_series = (await series_summaries(session, [series]))[0]
    review.target_issue = (await issue_summaries(session, [issue]))[0]
    review.target_editions = [line.description for line in edition.lines]
    return choice.scope


async def apply(
    session: AsyncSession,
    review: ImportReview,
    scope: dict[str, Any],
    actor: int,
    *,
    follow_up: bool = False,
) -> None:
    if not review.series or not review.target_series:
        raise _blocked()
    # Hand the exact, key-confirmed evidence to the shared review workflow. It
    # verifies the scope again before claiming the job and updating counters.
    token = await sign_review_scope(session, scope)
    if review.action == "match_series":
        await choose_library_series(
            session,
            review.job_id,
            review.series.id,
            review.target_series.id,
            actor,
            token,
            follow_up=follow_up,
        )
        event = "import_follow_up_series_matched" if follow_up else "import_library_series_matched"
    elif review.action == "match_file" and review.file and review.target_issue:
        file = await assign_native_issue(
            session,
            review.job_id,
            review.file.id,
            review.target_issue.id,
            token,
            actor,
            select_file=False,
            follow_up=follow_up,
        )
        if file.status != ImportedFileStatus.MATCHED or file.include_in_import:
            raise _blocked()
        event = "import_follow_up_issue_matched" if follow_up else "import_library_issue_matched"
    else:
        raise _blocked()
    session.add(
        ImportJobLog(
            import_job_id=review.job_id,
            level="INFO",
            event=event,
            message=review.effect,
            data={
                "imported_series_id": review.series.id,
                "imported_file_id": review.file.id if review.file else None,
                "series_id": review.target_series.id,
                "issue_id": review.target_issue.id if review.target_issue else None,
            },
        )
    )
