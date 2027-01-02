"""Explicit review choices without changing legacy matched-file defaults."""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportSeriesStatus,
)
from pullbox.services.import_id_filter import selection_ids


def not_excluded_from_review() -> ColumnElement[bool]:
    """Old rows with no explicit choice retain their existing eligibility."""
    return func.coalesce(ImportedFile.diagnostics["review_selection"].as_boolean(), True).is_(True)


def set_review_file_selection(file: ImportedFile, selected: bool) -> None:
    file.include_in_import = selected
    file.diagnostics = {**dict(file.diagnostics or {}), "review_selection": selected}


async def sync_review_series_selection(
    session: AsyncSession,
    series: ImportedSeries,
) -> None:
    """Select a ready series only when at least one importable file is selected."""
    if series.status not in {ImportSeriesStatus.MATCHED, ImportSeriesStatus.DUPLICATE}:
        series.selected_for_import = False
        await session.flush()
        return
    await session.flush()
    selected_file_id = await session.scalar(
        select(ImportedFile.id)
        .where(
            ImportedFile.import_series_id == series.id,
            ImportedFile.status.in_([ImportedFileStatus.MATCHED, ImportedFileStatus.CONFIRMED]),
            ImportedFile.include_in_import.is_(True),
        )
        .limit(1)
    )
    series.selected_for_import = selected_file_id is not None
    await session.flush()


async def defer_excluded_review_files(session: AsyncSession, job_id: int) -> set[int]:
    """At confirmation, retain opted-out files as actionable Follow-up decisions."""
    files = list(
        (
            await session.scalars(
                select(ImportedFile).where(
                    ImportedFile.import_job_id == job_id,
                    ImportedFile.status.in_(
                        [ImportedFileStatus.MATCHED, ImportedFileStatus.CONFIRMED]
                    ),
                    ImportedFile.diagnostics["review_selection"].as_boolean().is_(False),
                )
            )
        ).all()
    )
    affected = {file.import_series_id for file in files}
    for file in files:
        file.status = ImportedFileStatus.NO_MATCH
        file.diagnostics = {**file.diagnostics, "review_deferred": True}
    if affected:
        selected_parents = set(
            (
                await session.scalars(
                    select(ImportedFile.import_series_id)
                    .where(
                        ImportedFile.import_series_id.in_(selection_ids(session, affected)),
                        ImportedFile.status.in_(
                            [ImportedFileStatus.MATCHED, ImportedFileStatus.CONFIRMED]
                        ),
                        not_excluded_from_review(),
                    )
                    .distinct()
                )
            ).all()
        )
        parents = (
            await session.scalars(
                select(ImportedSeries).where(
                    ImportedSeries.id.in_(selection_ids(session, affected))
                )
            )
        ).all()
        for parent in parents:
            if (
                parent.status in {ImportSeriesStatus.MATCHED, ImportSeriesStatus.DUPLICATE}
                and parent.id not in selected_parents
            ):
                parent.status = ImportSeriesStatus.RECOVERY_PENDING
                parent.selected_for_import = False
    await session.flush()
    return affected
