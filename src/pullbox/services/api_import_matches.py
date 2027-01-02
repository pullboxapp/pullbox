"""Stage a verified saved-library match, without selecting or importing a file."""

from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import ValidationError
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportJob,
    ImportJobLog,
)
from pullbox.models.issue import Issue
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.series import Series
from pullbox.schemas.api_imports import ImportReview, ReviewRequest
from pullbox.services.api_catalog import issue_summaries, series_summaries
from pullbox.services.import_edition_review import library_editions
from pullbox.services.import_editions import edition_observations
from pullbox.services.import_library_selection import (
    choose_library_series,
    library_selection_context,
    library_series_identity,
)
from pullbox.services.import_native_issue_choices import (
    assign_native_issue,
    native_issue_choice,
    native_review_context,
)
from pullbox.services.import_placement_edition import disagreement, file_facts, target_facts
from pullbox.services.import_review_scope import sign_review_scope


def _blocked() -> ValidationError:
    return ValidationError("Review the saved library match again.")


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
    if not review.series or not review.affected_files:
        raise _blocked()
    if request.library_series_id:
        series = await _target_series(session, request.library_series_id, lock)
        _, parent, scope = await library_selection_context(session, job.id, review.series.id, actor)
        if parent.cv_id is not None and parent.cv_id != series.comicvine_id:
            raise _blocked()
        identity = await library_series_identity(session, series)
        review.target_series = (await series_summaries(session, [series]))[0]
        return {**scope, "target": identity, "title": series.title, "year": series.year_start}

    if not review.file or not review.series.library_series_id or not request.library_issue_id:
        raise _blocked()
    # Reuse the execution ownership checks, including additional digital copies.
    from pullbox.services.api_import_execution import library_targets

    series = await _target_series(session, review.series.library_series_id, lock)
    issue = await session.get(Issue, request.library_issue_id, with_for_update=lock)
    if not issue or issue.series_id != series.id:
        raise _blocked()
    if lock:
        await session.execute(
            select(IssueExternalIdentity.id)
            .where(IssueExternalIdentity.issue_id == issue.id)
            .with_for_update()
        )
    await library_targets(session, set(), {issue.id: (series.id, issue.comicvine_id)}, lock=lock)
    _, parent, file, _, _ = await native_review_context(session, job.id, review.file.id)
    other = ImportedFile.matched_issue_id == issue.id
    if issue.comicvine_id is not None:
        other = or_(other, ImportedFile.matched_issue_cv_id == issue.comicvine_id)
    if await session.scalar(
        select(ImportedFile.id)
        .where(
            ImportedFile.import_job_id == job.id,
            ImportedFile.id != file.id,
            other,
        )
        .limit(1)
    ):
        raise _blocked()
    edition = (await library_editions(session, [issue]))[issue.id]
    choice = await native_issue_choice(
        session, job, parent, file, series, issue, actor, edition=edition
    )
    if not choice.eligible or edition.owned:
        raise _blocked()
    facts = await edition_observations(session, {issue.id})
    target = target_facts(issue.issue_type.value, issue.title, facts.get(issue.id, []))
    source = (file.diagnostics.get("source_metadata") or {}).get("publication_evidence")
    if disagreement(target, file_facts(source)):
        raise _blocked()
    review.target_series = (await series_summaries(session, [series]))[0]
    review.target_issue = (await issue_summaries(session, [issue]))[0]
    review.target_editions = [line.description for line in edition.lines]
    return choice.scope


async def apply(
    session: AsyncSession, review: ImportReview, scope: dict[str, Any], actor: int
) -> None:
    if not review.series or not review.target_series:
        raise _blocked()
    # Hand the exact, key-confirmed evidence to the shared review workflow. It
    # verifies the scope again before claiming the job and updating counters.
    token = await sign_review_scope(session, scope)
    if review.action == "match_series":
        await choose_library_series(
            session, review.job_id, review.series.id, review.target_series.id, actor, token
        )
        event = "import_library_series_matched"
    elif review.file and review.target_issue:
        file = await assign_native_issue(
            session,
            review.job_id,
            review.file.id,
            review.target_issue.id,
            token,
            actor,
            select_file=False,
        )
        if file.status != ImportedFileStatus.MATCHED or file.include_in_import:
            raise _blocked()
        event = "import_library_issue_matched"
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
