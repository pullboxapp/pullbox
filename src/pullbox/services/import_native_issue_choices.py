"""Bounded saved-catalog choices for native import rows; no provider or file I/O."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import String, cast, func, or_, select, update

from pullbox.core.exceptions import ValidationError
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models.import_job import (
    ImportControlRequest,
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportJob,
    ImportJobStatus,
    ImportSeriesStatus,
)
from pullbox.models.issue import Issue
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.providers.base import IssueSummary
from pullbox.services.import_edition_review import edition_reason, library_editions
from pullbox.services.import_file_match_targets import FileMatchTargetIndex
from pullbox.services.import_metron_matching import (
    import_identity_namespace,
    load_metron_issue_targets,
    metron_file_candidate,
    native_review_source,
    verified_native_import_series,
)
from pullbox.services.import_review_file_assignment import (
    apply_review_file_assignment,
    load_review_file,
)
from pullbox.services.import_review_scope import review_scope, verify_review_scope

if TYPE_CHECKING:
    from sqlalchemy import Select
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.series import Series
    from pullbox.services.import_edition_review import EditionChoice


@dataclass
class NativeIssueChoice:
    issue: Issue
    eligible: bool
    scope: dict[str, Any]
    token: str = ""


async def native_review_context(
    session: AsyncSession, job_id: int, file_id: int, *, follow_up: bool = False
) -> tuple[ImportJob, ImportedSeries, ImportedFile, Series, IdentityNamespace]:
    if follow_up:
        from pullbox.core.exceptions import NotFoundError
        from pullbox.services.import_orphan_recovery_context import load_orphan_recovery_item

        file = await session.get(ImportedFile, file_id)
        if file is None or file.import_job_id != job_id:
            raise NotFoundError("ImportedFile", file_id)
        job, parent = await load_orphan_recovery_item(session, file.import_series_id)
        if job.control_request != ImportControlRequest.NONE:
            raise ValidationError("This import is busy. Try again after it finishes.")
    else:
        job, parent, file = await load_review_file(session, job_id, file_id)
    manual = parent.diagnostics.get("manual_library_series")
    namespace: IdentityNamespace | None
    if manual:
        from pullbox.models.series import Series
        from pullbox.services.import_library_selection import library_series_identity

        series = await session.get(Series, parent.series_id)
        if series is None or await library_series_identity(session, series) != manual:
            raise ValidationError(
                "The selected library series links changed. Review its metadata first."
            )
        from pullbox.core.metadata_identity import IdentityNamespace

        namespace = IdentityNamespace(manual["namespace"])
    else:
        series = await verified_native_import_series(session, parent)
        namespace = import_identity_namespace(parent.diagnostics.get("metron_import", {}))
    if (
        not native_review_source(job, parent)
        or (not follow_up and parent.status != ImportSeriesStatus.DUPLICATE)
        or parent.user_selected_cv_id is not None
        or series is None
        or series.id != parent.series_id
        or namespace is None
    ):
        raise ValidationError("Review the linked series metadata, then recheck its identity first.")
    if file.status not in {
        ImportedFileStatus.NO_MATCH,
        ImportedFileStatus.MATCHED,
        ImportedFileStatus.CONFIRMED,
        ImportedFileStatus.CONFLICT,
    }:
        raise ValidationError("Resolve source inspection before assigning this file.")
    return job, parent, file, series, namespace


async def native_issue_indexes(
    session: AsyncSession, series: Series, file: ImportedFile, issues: list[Issue]
) -> dict[int, FileMatchTargetIndex]:
    """Load links in bulk but evaluate each candidate with only its own identity evidence."""
    page = FileMatchTargetIndex(existing_series=series, issue_entries=[(i, False) for i in issues])
    for issue in issues:
        cv = issue.comicvine_id
        if cv is not None:
            page.cv_id_map[cv] = (issue.id, cv, False, issue, issue.title)
    await load_metron_issue_targets(session, page, [file])
    indexes = {
        i.id: FileMatchTargetIndex(
            existing_series=series,
            issue_entries=[(i, False)],
            series_provider_ids=page.series_provider_ids,
        )
        for i in issues
    }
    for key, entry in page.provider_id_map.items():
        if entry[0] is not None:
            indexes[entry[0]].provider_id_map[key] = entry
    return indexes


def native_issue_match(
    parent: ImportedSeries, file: ImportedFile, issue: Issue, index: FileMatchTargetIndex
) -> tuple[bool, dict[str, Any] | None]:
    candidate, _ = metron_file_candidate(file, index)
    selection = None
    manual = parent.diagnostics.get("manual_library_series")
    from pullbox.services.import_library_selection import (
        has_compiled_series_choice,
        reviewed_issue_proof,
    )

    explicit_choice = bool(manual) or (candidate is None and has_compiled_series_choice(file))
    if explicit_choice:
        selection = reviewed_issue_proof(file, issue, index)
    eligible = selection is not None if explicit_choice else candidate is not None
    return eligible, selection


async def native_issue_choice(
    session: AsyncSession,
    job: ImportJob,
    parent: ImportedSeries,
    file: ImportedFile,
    series: Series,
    issue: Issue,
    actor_id: int,
    *,
    edition: EditionChoice | None = None,
) -> NativeIssueChoice:
    index = (await native_issue_indexes(session, series, file, [issue]))[issue.id]
    eligible, selection = native_issue_match(parent, file, issue, index)
    if edition_reason(file) and edition is None:
        edition = (await library_editions(session, [issue]))[issue.id]
    return NativeIssueChoice(
        issue,
        eligible and issue.series_id == series.id,
        {
            "actor": actor_id,
            "action": "assign-native",
            "scope": review_scope(job, parent, file),
            "series_id": series.id,
            "issue_id": issue.id,
            "series_links": [list(key) for key in sorted(index.series_provider_ids)],
            "issue_links": [list(key) for key in sorted(index.provider_id_map)],
            "number": issue.effective_issue_number_text,
            "title": issue.title,
            **({"edition": edition.evidence} if edition_reason(file) and edition else {}),
            "manual_series": parent.diagnostics.get("manual_library_series"),
            "selection": selection,
        },
    )


def native_issue_query(
    series_id: int,
    namespace: IdentityNamespace,
    query: str,
    *,
    include_other_native: bool = False,
) -> Select[Issue]:
    verified = select(IssueExternalIdentity.issue_id).where(
        IssueExternalIdentity.identity_namespace.in_(
            [IdentityNamespace.METRON, IdentityNamespace.GCD]
        )
        if include_other_native
        else IssueExternalIdentity.identity_namespace == namespace,
        IssueExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
    )
    filters = [Issue.series_id == series_id, Issue.id.in_(verified)]
    if query.strip():
        text = query.strip().lower()
        number = func.coalesce(
            func.nullif(Issue.issue_number_text, ""), cast(Issue.issue_number, String)
        )
        filters.append(
            or_(
                func.lower(number).contains(text, autoescape=True),
                func.lower(Issue.title).contains(text, autoescape=True),
            )
        )
    return (
        select(Issue)
        .where(*filters)
        .order_by(Issue.issue_number, Issue.issue_number_text, Issue.id)
    )


async def native_issue_page(
    session: AsyncSession,
    series_id: int,
    namespace: IdentityNamespace,
    page: int,
    query: str,
    *,
    include_other_native: bool = False,
) -> tuple[list[Issue], int, int]:
    stmt = native_issue_query(
        series_id, namespace, query, include_other_native=include_other_native
    )
    total = int(
        await session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
    )
    pages = max(1, (total + 24) // 25)
    page = min(page, pages)
    issues = list(await session.scalars(stmt.offset((page - 1) * 25).limit(25)))
    return issues, page, pages


async def assign_native_issue(
    session: AsyncSession,
    job_id: int,
    file_id: int,
    issue_id: int,
    token: str,
    actor_id: int,
    *,
    select_file: bool = True,
    follow_up: bool = False,
) -> ImportedFile:
    job, parent, file, series, namespace = await native_review_context(
        session, job_id, file_id, follow_up=follow_up
    )
    if follow_up and (
        select_file
        or file.status != ImportedFileStatus.NO_MATCH
        or file.include_in_import
        or file.matched_issue_id is not None
        or file.matched_issue_cv_id is not None
        or file.library_file_id is not None
    ):
        raise ValidationError("Only an unmatched file may be staged for Follow-up.")
    issue = await session.get(Issue, issue_id)
    if issue is None or issue.series_id != series.id:
        raise ValidationError("The chosen issue does not belong to this verified library series.")
    choice = await native_issue_choice(session, job, parent, file, series, issue, actor_id)
    if not choice.eligible:
        raise ValidationError(
            "The embedded identities or issue number do not agree with this verified issue. "
            "Correct the linked metadata or source evidence and recheck it, or skip this file."
        )
    await verify_review_scope(session, token, choice.scope)
    claimed = await session.scalar(
        update(ImportJob)
        .where(
            ImportJob.id == job_id,
            ImportJob.status
            == (ImportJobStatus.COMPLETED if follow_up else ImportJobStatus.REVIEW),
            ImportJob.control_request == ImportControlRequest.NONE,
            ImportJob.archived_at.is_(None),
            ImportJob.progress_revision == job.progress_revision,
        )
        .values(progress_revision=ImportJob.progress_revision + 1)
        .returning(ImportJob.id)
    )
    if claimed is None:
        raise ValidationError("This import is no longer available for review.")
    external_id = await session.scalar(
        select(IssueExternalIdentity.external_id)
        .where(
            IssueExternalIdentity.issue_id == issue.id,
            IssueExternalIdentity.identity_namespace.in_(
                [IdentityNamespace.METRON, IdentityNamespace.GCD]
            )
            if choice.scope["selection"]
            else IssueExternalIdentity.identity_namespace == namespace,
            IssueExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
        )
        .order_by(IssueExternalIdentity.identity_namespace, IssueExternalIdentity.external_id)
        .limit(1)
    )
    if external_id is None:
        raise ValidationError("This issue no longer has a verified provider identity. Recheck it.")
    summary = IssueSummary(
        external_id,
        issue.issue_number,
        issue.title,
        issue.release_date.isoformat() if issue.release_date else None,
        issue.cover_url,
        issue.issue_type.value,
        issue.effective_issue_number_text,
    )
    result = await apply_review_file_assignment(
        session,
        job,
        parent,
        file,
        parent,
        issue,
        summary,
        issue_cv_id=issue.comicvine_id,
        method="library_review" if choice.scope["selection"] else f"{namespace.value}_id",
        select_file=select_file,
        stage_follow_up=follow_up,
    )
    if choice.scope["selection"]:
        result.diagnostics = {
            **result.diagnostics,
            "reviewed_library_issue": choice.scope["selection"],
        }
    return result
