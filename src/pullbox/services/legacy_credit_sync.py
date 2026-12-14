"""Recognize the old Artist projection only on a proven, unchanged managed copy."""

import asyncio
from dataclasses import replace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.archive_metadata import ArchiveMetadataFiles
from pullbox.core.archive_metadata_fields import (
    COMICINFO_ROLES,
    comicinfo_credits,
    comicinfo_credits_match,
    cover_import_credits,
)
from pullbox.core.metadata_xml import MetadataXmlError, parse_metadata_xml
from pullbox.core.metroninfo_schema import metron_credit_roles
from pullbox.models import LibraryFile
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication, PublicationState
from pullbox.schemas.metadata_credits import MetadataCredit
from pullbox.services.archive_metadata_binding import ArchiveMetadataTarget
from pullbox.services.archive_metadata_publication import (
    ArchivePublicationError,
    _digest,
    _file_work,
    _receipt,
)
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.services.legacy_import_count import legacy_import_digest
from pullbox.utilities.comicinfo_creators import creator_roles_to_comicinfo_fields


def _matches(files: ArchiveMetadataFiles, credits: tuple[MetadataCredit, ...]) -> bool:
    roles = {role for credit in credits for role in credit.role.split(", ")}
    if not files.comicinfo.payload or not {role.title() for role in roles} <= set(
        metron_credit_roles()
    ):
        return False
    archive = reconcile_archive_metadata(files)
    existing = archive.comicinfo.issue.credits
    if not existing or existing == comicinfo_credits(credits, existing=existing):
        return False
    if files.metroninfo.payload:
        # The publication journal and digest must independently verify this pair.
        return archive.metroninfo.issue.credits == credits and comicinfo_credits_match(
            existing, credits, legacy_artist=True
        )
    # The importer supported fewer fields than today's editor. Require both
    # its actual output and an unambiguous round trip through the XML reader.
    try:
        root = parse_metadata_xml(files.comicinfo.payload, root_name="ComicInfo")
    except MetadataXmlError:
        return False
    if any(len(root.findall(tag)) > 1 for tag in COMICINFO_ROLES):
        return False
    expected = creator_roles_to_comicinfo_fields((c.name, c.role) for c in credits)
    if any(
        root.findtext(tag) != expected.get(tag) for tag in COMICINFO_ROLES if tag != "Penciller"
    ):
        return False
    older_projection = root.findtext("Penciller") != expected.get("Penciller")
    if older_projection:
        # Before e53614c6, the importer skipped the entire Penciller role if
        # any role for the same person mentioned the cover. Require an exact replay.
        older = creator_roles_to_comicinfo_fields(
            (c.name, c.role) for c in credits if "cover" not in c.role
        )
        if root.findtext("Penciller") != older.get("Penciller"):
            return False
    if any("," in c.name for c in credits):
        # Only consider structured name boundaries after every original field matched.
        archive = reconcile_archive_metadata(
            replace(files, legacy_artist_projection=True), import_credits=credits
        )
        existing = archive.comicinfo.issue.credits
    if older_projection:
        return existing == cover_import_credits(credits, original=True, existing=existing)
    return existing == comicinfo_credits(credits, legacy_artist=True, existing=existing)


async def artist_projection_digest(
    session: AsyncSession, target: ArchiveMetadataTarget, *, paired: bool | None = None
) -> str | None:
    """After the first paired save, only its finalized output can carry the projection."""
    binding = target.binding
    issue = binding.metadata.issues[0]
    row = (
        await session.execute(
            select(ArchiveMetadataPublication, LibraryFile.file_hash)
            .join(LibraryFile, LibraryFile.id == ArchiveMetadataPublication.library_file_id)
            .where(
                LibraryFile.id == binding.library_file_id,
                ArchiveMetadataPublication.state == PublicationState.FINALIZED,
            )
            .order_by(ArchiveMetadataPublication.id.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
    ).first()
    if row is None:
        if paired is True:
            return None
        return await legacy_import_digest(session, target, require_matched_issue=True)
    if paired is False:
        return None
    try:
        plan = _receipt(row[0]).plan
    except ArchivePublicationError:
        return None
    old = plan.target.binding
    if (
        not plan.legacy_artist_projection
        or plan.output_digest != row[1]
        or plan.target.path != target.path
        or old.library_file_id != binding.library_file_id
        or old.library_root_id != binding.library_root_id
        or old.metadata.series.local_id != binding.metadata.series.local_id
        or len(old.metadata.issues) != 1
        or old.metadata.issues[0].local_id != issue.local_id
        or not set(plan.series.identities) <= set(binding.metadata.series.identities)
        or not set(plan.issue.identities) <= set(issue.identities)
        or plan.issue.values.issue_number_text != issue.values.issue_number_text
        or plan.issue.values.credits != issue.values.credits
    ):
        return None
    return plan.output_digest


async def verified_artist_projection(
    session: AsyncSession, target: ArchiveMetadataTarget, files: ArchiveMetadataFiles
) -> bool:
    issue = target.binding.metadata.issues[0]
    credits = issue.values.credits
    if (
        target.path.suffix.casefold() != ".cbz"
        or not credits
        or not any(
            "artist" in roles or {"cover", "penciller"} <= roles
            for roles in (set(c.role.split(", ")) for c in credits)
        )
        or "credits" in issue.overrides
        or (
            issue.baseline
            and (
                issue.baseline.values.credits not in (None, credits)
                or any(o.field == "credits" and o.user_override for o in issue.baseline.origins)
            )
        )
        or not files.comicinfo.payload
        or files.comicinfo.diagnostics
        or files.metroninfo.diagnostics
        or files.metroninfo.entry_count != int(bool(files.metroninfo.payload))
        or not await asyncio.to_thread(_matches, files, credits)
    ):
        return False
    expected = await artist_projection_digest(
        session, target, paired=bool(files.metroninfo.payload)
    )
    await session.commit()
    return bool(
        expected
        and await _file_work(lambda stop: _digest(target.path, target.fingerprint, stop))
        == expected
    )
