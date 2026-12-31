"""Verify title punctuation and registered import labels for a bound issue."""

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.archive_metadata import ArchiveMetadataFiles
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.publisher_names import PublisherNames
from pullbox.services.archive_metadata_binding import ArchiveMetadataTarget
from pullbox.services.archive_metadata_preservation import preserved_roots
from pullbox.services.archive_metadata_publication import _digest, _file_work
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.services.archive_metadata_rendering import import_title_label, series_title_variant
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
    punctuation = series_title_variant(old, current)
    if punctuation and any(item.identity in issue.identities for item in archive.evidence):
        return old, False

    # Non-punctuation changes require both exact markers AND the original
    # provisional import. A shared issue ID by itself cannot rename a series.
    embedded = {item.identity for item in archive.evidence}
    expected = {
        ref
        for ref in series.identities
        if ref.namespace == IdentityNamespace.COMICVINE
        and ref.external_id == str(series.comicvine_id)
    }
    if not punctuation:
        publisher = series.values.publisher
        label = archive.comicinfo.series.publisher
        if (
            not import_title_label(old, current, publisher, series.values.series_type)
            or not publisher
            or not label
            or PublisherNames().split(label) != (publisher, None)
            or (old != f"{current} - Volume" and current != f"{label}: {old}")
            or not series.baseline
            or series.baseline.values.title != current
            or series.baseline.values.publisher != publisher
            or series.baseline.values.series_type != series.values.series_type
            or not series.values.year_start
            or preserved_roots(files)[0].findtext("Volume") != str(series.values.year_start)
        ):
            return None, False
        expected.update(
            ref
            for ref in issue.identities
            if ref.namespace == IdentityNamespace.COMICVINE
            and ref.external_id == str(issue.comicvine_id)
        )
        if len(expected) != 2:
            return None, False
    # A series marker plus the number is not proof of an issue. Only accept the
    # unchanged single-document import and its original verified issue backfill.
    if (
        files.metroninfo.entry_count
        or files.metroninfo.diagnostics
        or files.comicinfo.entry_count != 1
        or archive.comicinfo.issue.issue_number_text != issue.values.issue_number_text
        or not embedded
        or embedded != expected
    ):
        return None, False
    digest = await legacy_import_digest(session, target, original_title=old)
    await session.commit()
    if (
        digest
        and await _file_work(lambda stop: _digest(target.path, target.fingerprint, stop)) == digest
    ):
        return old, True
    return None, False
