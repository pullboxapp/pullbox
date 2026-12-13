"""Limit punctuation corrections to an identified issue and its bound series."""

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.archive_metadata import ArchiveMetadataFiles
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.services.archive_metadata_binding import ArchiveMetadataTarget
from pullbox.services.archive_metadata_publication import _digest, _file_work
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.services.archive_metadata_rendering import series_title_variant
from pullbox.services.legacy_import_count import legacy_import_digest

TITLE_PATHS = {"ComicInfo/Series[1]", "MetronInfo/Series[1]/Name[1]"}


async def inspect_title(
    session: AsyncSession, target: ArchiveMetadataTarget, files: ArchiveMetadataFiles
) -> tuple[str | None, bool]:
    """Return the exact old title and whether publication must recheck the import."""
    series = target.binding.metadata.series
    issue = target.binding.metadata.issues[0]
    current = series.values.title
    if (
        not current
        or target.path.suffix.casefold() != ".cbz"
        or "title" in series.overrides
        or (
            series.baseline
            and any(o.field == "title" and o.user_override for o in series.baseline.origins)
        )
    ):
        return None, False
    archive = await asyncio.to_thread(reconcile_archive_metadata, files)
    titles = {
        title
        for title in (archive.comicinfo.series.title, archive.metroninfo.series.title)
        if title and title != current
    }
    if (
        len(titles) != 1
        or archive.identity_conflicts
        or any(item.code != "unmapped_content" for item in archive.diagnostics)
    ):
        return None, False
    old = titles.pop()
    if not series_title_variant(old, current):
        return None, False
    if any(item.identity in issue.identities for item in archive.evidence):
        return old, False

    # A series marker plus the number is not proof of an issue. Only accept the
    # unchanged single-document import and its original verified issue backfill.
    if (
        files.metroninfo.entry_count
        or files.metroninfo.diagnostics
        or files.comicinfo.entry_count != 1
        or archive.comicinfo.issue.issue_number_text != issue.values.issue_number_text
        or not archive.evidence
        or not all(
            item.identity in series.identities
            and item.identity.namespace == IdentityNamespace.COMICVINE
            and item.identity.external_id == str(series.comicvine_id)
            for item in archive.evidence
        )
    ):
        return None, False
    expected = await legacy_import_digest(session, target, original_title=old)
    await session.commit()
    if (
        expected
        and await _file_work(lambda stop: _digest(target.path, target.fingerprint, stop))
        == expected
    ):
        return old, True
    return None, False
