"""Read-only examples for the naming editor, using the same inputs as Rename."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import Select, select
from sqlalchemy.orm import joinedload

from pullbox.core.exceptions import PullboxError
from pullbox.core.import_file_edition import saved_publication
from pullbox.core.library_naming import (
    build_series_relative_path,
    compute_target_filename,
    template_key_for_issue_type,
)
from pullbox.core.naming_fields import NamingDiagnostics
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, LibraryRoot
from pullbox.models.series import Series
from pullbox.schemas.config import NamingLibraryPreview, NamingSample
from pullbox.services.naming_context import folder_context, for_copy, issue_contexts

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.schemas.config import NamingSettingsPreviewRequest


def _samples(root_id: int | None) -> Select[LibraryFile]:
    return (
        select(LibraryFile)
        .join(LibraryFile.library_root)
        .join(LibraryFile.issue)
        .join(Issue.series)
        .where(
            LibraryRoot.enabled.is_(True),
            LibraryFile.storage_mode == LibraryFileStorageMode.MANAGED,
            LibraryRoot.id == root_id if root_id is not None else ~LibraryRoot.naming_policy.has(),
        )
    )


async def naming_samples(
    session: AsyncSession, root_id: int | None, query: str
) -> list[NamingSample]:
    """Only return labels and IDs. A preview never accepts a client-provided path."""
    statement = (
        _samples(root_id)
        .with_only_columns(LibraryFile.id, LibraryFile.file_name, LibraryRoot.name)
        .order_by(Series.title, LibraryFile.file_name, LibraryFile.id)
        .limit(10)
    )
    term = query.strip()
    if term:
        statement = statement.where(
            Series.title.icontains(term, autoescape=True)
            | LibraryFile.file_name.icontains(term, autoescape=True)
        )
    return [
        NamingSample(id=file_id, file_name=name, library=library)
        for file_id, name, library in await session.execute(statement)
    ]


async def preview_library_file(
    session: AsyncSession, request: NamingSettingsPreviewRequest
) -> NamingLibraryPreview:
    file = await session.scalar(
        _samples(request.library_root_id)
        .where(LibraryFile.id == request.library_file_id)
        .options(
            joinedload(LibraryFile.library_root),
            joinedload(LibraryFile.issue).joinedload(Issue.series).joinedload(Series.publisher),
        )
    )
    if not file or not file.issue or not file.issue.series:
        raise PullboxError(
            message="This file is no longer available in this scope. Choose another file.",
            code="NAMING_SAMPLE_UNAVAILABLE",
            status_code=404,
        )
    issue = file.issue
    series = issue.series
    policy = request.policy.model_dump()
    folder_data = await folder_context(session, series, request.policy.series_path_template)
    contexts = await issue_contexts(
        session,
        [(issue, series)],
        " ".join(v for k, v in policy.items() if k.endswith("_file_template")),
    )
    publication = saved_publication(file.naming_snapshot, issue.id)
    kind, data = for_copy(issue, contexts[issue.id], publication)
    result = NamingLibraryPreview(template_key=template_key_for_issue_type(kind))
    diagnostics = NamingDiagnostics()
    try:
        folder = build_series_relative_path(
            series, policy, metadata=folder_data, diagnostics=diagnostics
        )
        name = compute_target_filename(
            issue,
            series,
            Path(file.file_path),
            policy,
            issue_type_override=kind,
            publication=publication,
            metadata=data,
            original_path=(file.naming_snapshot or {}).get("source_path"),
            diagnostics=diagnostics,
        )
    except ValueError as exc:
        result.warnings.append(str(exc))
    else:
        result.path = str(folder / name)
        result.path_length = len(str(Path(file.library_root.path) / result.path))
        if result.path_length >= 260:
            result.warnings.append(
                "The full path reaches the 260-character limit of some apps. Consider fewer fields."
            )
    result.missing = sorted(diagnostics.missing)
    if diagnostics.truncated:
        result.warnings.append("A name exceeded 240 bytes and was shortened.")
    return result
