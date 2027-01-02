"""Advisory, database-only choices for the two reviewed Import matching actions."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError, PullboxError, ValidationError
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models.import_job import ImportedFile, ImportedSeries
from pullbox.models.issue import Issue
from pullbox.models.series import Series
from pullbox.schemas.api_imports import IssueCandidate, MatchBlock, SeriesCandidate
from pullbox.services import api_import_matches as matches
from pullbox.services import api_imports as workspace
from pullbox.services.api_catalog import issue_summaries, series_summaries
from pullbox.services.import_edition_review import library_editions
from pullbox.services.import_editions import edition_observations
from pullbox.services.import_native_issue_choices import (
    native_issue_indexes,
    native_issue_match,
    native_review_context,
)

_MESSAGES: dict[MatchBlock, str] = {
    "series_identity_conflict": "This group identifies a different Comic Vine series. Check links.",
    "issue_identity_conflict": "The saved provider IDs do not verify this issue. Check its links.",
    "issue_number_conflict": "The embedded number differs from the library issue number.",
    "source_evidence_missing": "No saved inspection is available. Recheck the source in Pullbox.",
    "source_evidence_conflict": "The saved source evidence conflicts. Review the file in Pullbox.",
    "owned": "The library already owns this issue. Review the existing copy.",
    "downloading": "A download is in progress for this issue. Check Downloads.",
    "competing_file": "Another file in this import already targets the issue. Review that match.",
    "edition_binding_conflict": "The binding evidence disagrees. Check hardcover and paperback.",
    "edition_volume_conflict": "The volume numbers disagree. Check the volume designation.",
    "edition_format_conflict": "The edition formats disagree. Check the publication details.",
}


def _unavailable() -> PullboxError:
    return PullboxError(
        "This item is not available for matching. Reload Import Review and check its actions.",
        "IMPORT_MATCH_UNAVAILABLE",
        409,
    )


async def series_context(session: AsyncSession, job_id: int, series_id: int) -> ImportedSeries:
    job = await workspace.require_job(session, job_id)
    group = await session.get(ImportedSeries, series_id)
    if not group or group.import_job_id != job_id:
        raise NotFoundError("ImportedSeries", series_id)
    record = (await workspace.series_records(session, job, [group]))[0]
    if "match_series" not in record.actions:
        raise _unavailable()
    # The summary counts statuses only. A hold on even one member prevents group review.
    files = await session.stream_scalars(
        select(ImportedFile)
        .where(ImportedFile.import_series_id == series_id)
        .execution_options(yield_per=100)
    )
    try:
        async for file in files:
            if file.import_job_id != job_id or not workspace.unmatched_file(file):
                raise _unavailable()
    finally:
        await files.close()
    return group


async def series_candidates(
    session: AsyncSession, group: ImportedSeries, rows: list[Series]
) -> list[SeriesCandidate]:
    result = []
    for row, summary in zip(rows, await series_summaries(session, rows), strict=True):
        reason = matches.series_block(group, row)
        result.append(
            SeriesCandidate(
                target_series=summary,
                eligible=reason is None,
                blocked_reason=reason,
                message=_MESSAGES[reason] if reason else None,
            )
        )
    return result


async def file_context(
    session: AsyncSession, job_id: int, file_id: int
) -> tuple[ImportedSeries, ImportedFile, Series, IdentityNamespace]:
    job = await workspace.require_job(session, job_id)
    file = await session.get(ImportedFile, file_id)
    if not file or file.import_job_id != job_id:
        raise NotFoundError("ImportedFile", file_id)
    group = await session.get(ImportedSeries, file.import_series_id)
    if not group or group.import_job_id != job_id:
        raise NotFoundError("ImportedFile", file_id)
    record = (await workspace.file_records(session, job, [file], [group]))[0]
    if "match_file" not in record.actions:
        raise _unavailable()
    try:
        _, _, _, series, namespace = await native_review_context(session, job_id, file_id)
    except ValidationError as exc:
        raise PullboxError(
            "The saved series links could not be verified. Review the series in Pullbox.",
            "IMPORT_SERIES_UNVERIFIED",
            409,
        ) from exc
    return group, file, series, namespace


async def issue_candidates(
    session: AsyncSession,
    group: ImportedSeries,
    file: ImportedFile,
    series: Series,
    rows: list[Issue],
) -> list[IssueCandidate]:
    if not rows:
        return []
    blocked = await matches.unavailable(session, file, rows)
    editions = await library_editions(session, rows)
    facts = await edition_observations(session, {i.id for i in rows})
    indexes = await native_issue_indexes(session, series, file, rows)
    result = []
    for issue, summary in zip(rows, await issue_summaries(session, rows), strict=True):
        edition = editions[issue.id]
        reason = blocked.get(issue.id)
        if not reason:
            eligible, _ = native_issue_match(group, file, issue, indexes[issue.id])
            reason = matches.issue_block(file, issue, eligible, facts.get(issue.id, []))
        result.append(
            IssueCandidate(
                target_issue=summary,
                target_editions=[line.description for line in edition.lines],
                eligible=reason is None,
                blocked_reason=reason,
                message=_MESSAGES[reason] if reason else None,
            )
        )
    return result
