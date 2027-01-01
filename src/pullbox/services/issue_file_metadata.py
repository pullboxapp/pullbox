"""Read-only approval and journaled writing of existing managed CBZ metadata."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from pydantic import TypeAdapter
from sqlalchemy import false, select

from pullbox.core.archive import ArchiveError
from pullbox.core.archive_metadata import (
    MAX_METADATA_BYTES,
    ArchiveMetadataFiles,
    MetadataReadDiagnostic,
    read_archive_metadata,
)
from pullbox.core.archive_metadata_fields import (
    COMICINFO_ALIASES,
    COMICINFO_FORMAT_ALIASES,
    COMICINFO_ROLES,
    archive_format_label,
    archive_issue_identities,
    archive_language_code,
)
from pullbox.core.comicinfo_text import SINGLE_DOCUMENT
from pullbox.models import LibraryFile
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication, PublicationState
from pullbox.models.library_conversion import LibraryConversion
from pullbox.schemas.issue_file_metadata import (
    FileMetadataChange,
    FileMetadataChoices,
    FileMetadataConflict,
    FileMetadataPreview,
    FileMetadataSource,
    FileRatingResult,
    FileScalarResult,
    PublisherIdRemoval,
    SharedXmlChoices,
)
from pullbox.schemas.issue_metadata_editor import (
    EDITOR_XML_FIELDS,
    HIDDEN_ISSUE_XML_FIELDS,
    ISSUE_EDITOR_FIELDS,
    LIBRARY_ISSUE_FIELDS,
    IssueMetadataEditorReview,
    ManagedIssueReview,
    RefreshedIssueReview,
)
from pullbox.schemas.metadata_labels import MANAGED_LIST_FIELDS, METRON_TITLE_LISTS
from pullbox.schemas.metadata_snapshot import (
    FieldOrigin,
    SharedAgeRating,
    field_domain,
    paired_rating,
)
from pullbox.services.archive_metadata_binding import (
    ArchiveMetadataBinding,
    ArchiveMetadataBindingError,
    ArchiveMetadataTarget,
    archive_primary_identity,
    assemble_archive_metadata_state,
    assemble_bound_archive_metadata,
    inspect_archive_metadata_target,
    read_archive_metadata_binding,
    require_unowned_metadata_file,
    revalidate_archive_metadata_binding,
    select_archive_primary_identity,
)
from pullbox.services.archive_metadata_finalization import finalize_archive_publication
from pullbox.services.archive_metadata_preservation import (
    SHARED_FIELD_LABELS,
    comicinfo_only_rating,
    embedded_metron_titles,
    managed_list_sync_states,
    preserved_roots,
    price_sync_state,
    rating_sync_state,
    review_preserved_roots,
    shared_xml_choices,
)
from pullbox.services.archive_metadata_publication import (
    ArchivePublicationError,
    inspect_archive_publication,
    load_archive_publication,
    prepare_archive_publication,
    publish_archive_publication,
    reconcile_archive_publication,
    record_archive_publication,
    verified_source_digest,
)
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.services.archive_metadata_rendering import (
    _SOURCES,
    ArchiveMetadataRenderError,
    comicvine_note_markers,
    render_archive_metadata,
)
from pullbox.services.archive_series_metadata import file_series_values
from pullbox.services.issue_file_metadata_review import (
    PUBLISHER_PATHS,
    additive_credits,
    comicinfo_credit_additions,
    identified_comicinfo,
    identified_paired_summary,
    review_credit_losses,
    review_metadata_fields,
    verified_comicinfo_corrections,
    verified_publisher_alias,
)
from pullbox.services.issue_sync_choices import (
    content_rating_choices,
    fill_characters,
    fill_content_rating,
    repeated_labels,
    suggest_distinct_labels,
    suggest_sync_choices,
)
from pullbox.services.library_mutation_coordination import lock_file_mutation_admission
from pullbox.services.summary_sync import (
    reconcile_summary,
    restores_library_summary,
    restores_summary,
)
from pullbox.services.verified_issue_sync import (
    RATING_REPAIRS,
    apply_repairs,
    rating_review_note,
    repair_fields,
    verified_file_credits,
    verified_repairs,
)
from pullbox.utilities.executors.archive_metadata_staging import stage_cbz_metadata_interruptible
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation
from pullbox.utilities.job_queue_cancellation import drain_task

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from pullbox.core.metadata_identity import ExternalIdentityRef
    from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorField
    from pullbox.schemas.metadata_credits import MetadataCredit
    from pullbox.schemas.metadata_issue_arcs import ArcProjection
    from pullbox.schemas.metadata_labels import GenreProjection
    from pullbox.schemas.metadata_snapshot import MetadataSnapshot
    from pullbox.schemas.metadata_sources import ProviderIssueRead
    from pullbox.schemas.publication import PublicationRead
    from pullbox.services.acquisition_projection import InitialProjection
    from pullbox.services.archive_metadata_reconciliation import ArchiveMetadataReconciliation
    from pullbox.services.archive_metadata_rendering import RenderedArchiveMetadata
    from pullbox.services.metadata_series_refresh_state import SeriesRefreshState
    from pullbox.utilities.executors.archive_subprocess import ControlCheck, ProgressCallback


def repairable_metadata_field_error(exc: ArchiveMetadataRenderError) -> bool:
    return exc.code in {
        "invalid_price",
        "rating_override_changed",
        "label_override_changed",
        "publisher_required",
    } or (exc.code == "unsupported_content" and exc.field in {"StoryArc", "StoryArcNumber"})


COUNT_CHECKSUM_REVIEW = (
    "The verified catalog has grown, but this file has no saved checksum. "
    "Review the library count in Edit metadata, or use Review current copies under "
    "Legacy file checksums in Utilities before synchronizing again."
)

PROPAGATION_REVIEW_MESSAGE = (
    "Pullbox could not verify this comic after an interrupted metadata update. "
    "The file was left unchanged and is blocked from further updates. "
    "Open Review issue to check its Library File path. "
    "Use Preview comic files to continue with other issues."
)


def file_metadata_error(exc: BaseException) -> str:
    from pullbox.services.issue_metadata_editor import IssueMetadataEditError
    from pullbox.services.metadata_credits import AmbiguousCreatorError

    if isinstance(exc, (IssueMetadataEditError, AmbiguousCreatorError)):
        return str(exc)
    code = getattr(exc, "code", "")
    if code == "archive_decompressed_size":
        return (
            "The expanded comic exceeds the archive size limit. The original comic was not changed."
        )
    if code == "unsafe_comicinfo_archive":
        return (
            "The comic failed the archive safety check. Check the file paths, duplicate "
            "entries and expanded size in a separate copy before using Import File. "
            "The original comic was not changed."
        )
    if code == "comicinfo_layout":
        return (
            "Pullbox could not identify a single primary XML file. In a separate copy, "
            "keep one ComicInfo.xml and one MetronInfo.xml at the top level, then use Import File. "
            "The original comic was not changed."
        )
    if code == "invalid_output" and getattr(exc, "field", "") == "credits":
        return (
            "MetronInfo.xml does not support a proposed creator role. Open Edit metadata "
            "and review Creator credits. No role was replaced and no file was changed."
        )
    if code == "invalid_input" and (name := getattr(exc, "field", "")) in {
        "ComicInfo",
        "MetronInfo",
    }:
        return (
            f"Pullbox cannot safely read the existing {name}.xml for editing. "
            "Correct the XML in a separate copy of the comic, then use Import File on the "
            "issue page and review the Replace File confirmation."
        )
    if code == "invalid_price":
        return (
            "In Edit metadata, choose Review comic file if shown and edit Cover prices. "
            "For import or recovery, use Edit issue fields. Enter a two-letter country code "
            "and a decimal amount for each price, or choose Clear value. No file was changed."
        )
    if code == "comicinfo_text_identity_change":
        return (
            "This edit would change a comic identifier spanning neighboring ComicInfo.xml "
            "fields. Leave the affected field unchanged or correct the source, then preview again."
        )
    if code == "unsafe_note_edit":
        return (
            "Notes cannot be safely written with this file's protected identity evidence. "
            "Shorten the note or correct the source, then preview again. No file was changed."
        )
    if code in {"rating_override_changed", "label_override_changed"}:
        field = getattr(exc, "field", "")
        label = {
            "MainCharacterOrTeam": "main character or team",
            "AlternateSeries": "alternate series",
            "AlternateNumber": "number in alternate series",
            "AlternateCount": "total in alternate series",
            "AlternativeNumber": "alternative issue number",
            "CollectionTitle": "collection title",
            "Reprints": "reprints",
            "Stories": "story titles",
            "Prices": "cover prices",
            "Universes": "universes",
            "MangaVolume": "manga volume",
            "SeriesGroup": "series groups",
            "BlackAndWhite": "black and white",
            "Manga": "manga",
            "Review": "review",
            "ScanInformation": "scan information",
            "StoryArc": "embedded story arcs",
        }.get(field, SHARED_FIELD_LABELS.get(field, "metadata"))
        return (
            f"The file no longer matches your saved {label}. Open Edit metadata on "
            "the issue and choose Review comic file if shown. "
            f"Check {label.capitalize()} in the editor or under Additional file fields. "
            "Preview the value to keep. No file was changed."
        )
    if code == "ambiguous_list_id":
        if getattr(exc, "field", "") == "Universes":
            return (
                "Multiple Metron universes have the same name and designation. Pullbox cannot "
                "tell which ID to keep. Omit that pair from your correction or correct its IDs "
                "in the source, then preview again. No file was changed."
            )
        label = getattr(exc, "field", "entries").lower()
        return (
            f"Multiple Metron {label} share a name. Pullbox cannot tell which identifier to keep. "
            "Remove that name from your proposed list, or correct its IDs in the source, "
            "then preview again. No file was changed."
        )
    if code == "catalog_count_review":
        if getattr(exc, "field", "") == "missing_checksum":
            return COUNT_CHECKSUM_REVIEW
        return (
            "The embedded issue count differs from the library catalog. "
            "Pullbox could not confirm an earlier count it wrote. "
            "Review Issue count in Edit metadata before replacing it."
        )
    if code == "propagation_pair_required":
        return (
            "This file needs a reconciled XML pair first. Open its issue page, "
            "choose Edit metadata and then Review comic file if shown, "
            "then preview this series again."
        )
    if code == "propagation_issue_override":
        return (
            "An issue-level manual correction protects a selected field. Review it in "
            "Edit metadata on the issue page; this file was left unchanged."
        )
    if code in {"propagation_value_unset", "propagation_library_value_lost"}:
        field = {
            "year_start": "Start year",
            "volume": "Volume",
            "publisher": "Publisher",
            "language": "Language",
        }.get(getattr(exc, "field", ""), "the selected field")
        reason = (
            "The series no longer has its saved correction."
            if code == "propagation_library_value_lost"
            else "The comic has a value that is missing from the series."
        )
        return (
            f"{reason} To keep the comic's value, leave this field unchecked. "
            f"To change it, open Edit metadata on the series, set {field} or choose "
            "Clear value, then preview again."
        )
    if code == "propagation_volume_count_unset":
        return (
            "The comic has a total volume count but the library does not. Open Edit metadata "
            "on the series and set Total volumes or choose Clear value, then preview again. "
            "To keep the comic's count, leave Total volumes unchecked."
        )
    if code == "propagation_titles_unset":
        return (
            "The comic has alternate publication titles but the library does not. In Edit metadata "
            "on the series, enter the titles or choose Clear value, then preview again. "
            "Leave Alternate publication titles unchecked to keep the comic's values."
        )
    if code == "propagation_titles_identity":
        return (
            "This change would remove an embedded title identifier. Keep its exact title and "
            "language in the series editor, or leave this comic unselected. No file was changed."
        )
    if code == "propagation_titles_legacy_xml":
        return (
            "Writing these titles would also require updating unrelated MetronInfo.xml fields. "
            "Review the XML pair in Edit metadata (Review comic file if shown) on the issue "
            "page, or leave this comic "
            "unselected. No file was changed."
        )
    if code in {"propagation_titles_ambiguous", "propagation_titles_annotated"}:
        return (
            "The comic contains repeated titles in the same language or annotated title entries. "
            "Pullbox cannot replace them safely. Leave this comic unselected or correct its "
            "embedded list before previewing again."
        )
    if code == "editor_conversion_required":
        return (
            "This editor updates managed CBZ files without conversion. Convert this file to CBZ "
            "using the existing conversion workflow, then open Edit metadata again."
        )
    if code == "partial_issue":
        return (
            "The embedded issue number identifies a story-only extract, not a complete issue. "
            "The file was left unchanged. Open the issue page and search for a complete copy "
            "or use Import File with a complete copy and review the Replace File confirmation. "
            "Changing the metadata cannot restore missing stories."
        )
    if code == "output_disagreement":
        label = {
            "Summary": "summary",
            "description": "summary",
            "Number": "issue number",
            "issue_number_text": "issue number",
            "title": "title",
            "credits": "credits",
        }.get(getattr(exc, "field", ""), "metadata")
        return (
            f"Pullbox could not validate the {label} in its generated XML pair. "
            "The comic was left unchanged; no new download is needed. "
            "Please report this validation error before retrying."
        )
    if code == "snapshot_disagrees":
        return (
            "Pullbox's final verification did not match the approved metadata preview. "
            "The comic was left unchanged; there is no need to download it again. "
            "Please report this error before retrying."
        )
    if code == "unresolved_conflicts":
        return "Choose a value for each conflicting field and update the preview before writing."
    if code in {"invalid_choice", "choices_changed"}:
        return "The available metadata choices changed. Preview again and review each field."
    if code == "archive_unreadable":
        return "This comic archive cannot be read. Replace or repair it, then preview again."
    if code == "publisher_required":
        return (
            "An imprint needs a series publisher in MetronInfo.xml. Set or verify the publisher "
            "in the series editor, or choose Clear value for Imprint in the issue editor. "
            "Then update the preview. The file was left unchanged."
        )
    if code == "resource_metadata_change" and getattr(exc, "field", "") == "publisher":
        return (
            "The MetronInfo.xml publisher ID is attached to a different name. "
            "Keep the embedded publisher or check the issue's Metron and GCD links and "
            "the GCD Local catalog, then reopen the editor. The file was left unchanged."
        )
    if getattr(exc, "field", "") == "credits":
        if code == "resource_metadata_change":
            return (
                "This edit to creator credits could remove or reassign a creator or role ID. "
                "The file was left unchanged. To add someone, keep the existing MetronInfo.xml "
                "names and roles "
                "and add a new creator on a separate line. If the existing names are ambiguous, "
                "keep the MetronInfo.xml credits unchanged. Then update the preview."
            )
        if code == "unsupported_content":
            return (
                "The selected creator credits cannot be written safely to both ComicInfo.xml "
                "and MetronInfo.xml. Review the creator names and roles, then preview again. "
                "The file was left unchanged."
            )
    if code == "library_value_conflict":
        field = (getattr(exc, "field", None) or "").removeprefix("xml.")
        label = "universes" if field == "Universes" else SHARED_FIELD_LABELS.get(field, "metadata")
        return (
            f"The comic file and library disagree about {label}. "
            "Open Edit metadata on the issue to choose what to keep. The file was left unchanged."
        )
    if code == "unreconciled_field":
        field = (getattr(exc, "field", None) or "metadata").removeprefix("xml.")
        if field == "issue.description" or field in SHARED_FIELD_LABELS:
            label = "Summary" if field == "issue.description" else SHARED_FIELD_LABELS[field]
            return (
                f"ComicInfo.xml and MetronInfo.xml disagree about {label}. "
                "Open Edit metadata on the issue to choose what to keep. "
                "The file was left unchanged."
            )
        label = (
            field.replace("_", " ") if field in {"title", "issue_count", "credits"} else "metadata"
        )
        return (
            f"File and library metadata disagree about {label}. "
            "The file was left unchanged; review these existing values before writing."
        )
    if code == "reference_only":
        return (
            "Files kept in place are not modified. Use a separate managed copy to write metadata."
        )
    if code in {"root_not_managed", "readonly_source"}:
        return "This library location is read-only. Choose a writable managed library copy."
    if code == "import_operation_active":
        return (
            "An unfinished import or rollback still controls this file. "
            "Finish or cancel that operation, then retry. "
            "Completed import history does not block edits."
        )
    if code in {
        "identity_requires_review",
        "parent_identity_missing",
        "unverified_identity",
        "identity_conflict",
    }:
        return "Review and verify the issue and series provider links before writing this file."
    if code == "unsupported_format":
        return "File metadata writing supports managed CBZ, CBR, CB7, and PDF files."
    if code == "trash_not_configured":
        return (
            "Configure a library trash directory in Utilities settings "
            "before converting this comic."
        )
    if code in {"target_missing", "source_unavailable"}:
        return (
            "The registered comic file is unavailable. Restore or reconcile it, then preview again."
        )
    if code == "issue_number_review":
        return "Choose the alternative issue number in Edit metadata before syncing this comic."
    if code == "propagation_publication_review":
        return PROPAGATION_REVIEW_MESSAGE
    if code in {"publication_busy", "publication_review"}:
        return (
            "A previous file operation needs review. "
            "Check Utilities before writing this file again."
        )
    if code in {
        "approval_changed",
        "binding_changed",
        "source_changed",
        "file_changed",
        "directories_changed",
    }:
        return "The file or metadata changed after preview. Preview again before writing."
    if code == "invalid_database_metadata":
        return (
            "The selected metadata cannot be stored in the library. "
            "Choose a supported series classification or status, then preview again."
        )
    return (
        "The embedded metadata could not be safely reconciled. "
        "Check the file and provider matches, then preview again."
    )


@dataclass(frozen=True)
class PreparedFileMetadata:
    target: ArchiveMetadataTarget
    series: MetadataSnapshot
    issue: MetadataSnapshot
    primary: ExternalIdentityRef | None
    preview: FileMetadataPreview
    approved_resource_limit: int | None = None
    shared_choices: SharedXmlChoices | None = None
    effective_editor: IssueMetadataEditorReview | None = None
    previous_catalog_count: int | None = None
    registered_count_digest: str | None = None
    legacy_artist_projection: bool = False
    file_credits: tuple[MetadataCredit, ...] = ()
    verified_series_title: str | None = None
    verified_paired_date: bool = False
    title_from_import: bool = False
    equivalent_format_change: tuple[str, str] | None = None
    binding_proof: str | None = None
    preserve_genre_variants: bool = False
    preserved_summaries: tuple[str | None, str | None] | None = None
    genre_projection: GenreProjection | None = None
    arc_projection: ArcProjection | None = None
    comicinfo_corrections: frozenset[str] = frozenset()
    equivalent_alias_changes: frozenset[str] = frozenset()
    verified_id_fields: frozenset[str] = frozenset()
    check_prior_links: bool = False
    prior_link_additions: frozenset[str] = frozenset()
    verified_gap_fields: frozenset[str] = frozenset()
    check_embedded_gaps: bool = False
    embedded_fills: frozenset[str] = frozenset()
    gap_digest: str | None = None
    verified_story_fields: frozenset[str] = frozenset()
    verified_spacing_fields: frozenset[str] = frozenset()
    verified_reference_fields: frozenset[str] = frozenset()
    managed_replacements: frozenset[str] = frozenset()

    @property
    def recovered_rating(self) -> bool:
        return not RATING_REPAIRS.isdisjoint(self.comicinfo_corrections)

    @property
    def library_only(self) -> bool:
        return self.rating_only or bool(
            self.embedded_fills
            and self.gap_digest
            and not self.preview.changes
            and self.preview.ready
            and not self.preview.conflicts
            and not self.preview.provider_ids
            and not self.preview.rating_confirmation
            and not self.preview.converts_to_cbz
        )

    @property
    def rating_only(self) -> bool:
        """The verified XML already agrees; only the library placeholder needs repair."""
        return (
            self.recovered_rating
            and self.preview.ready
            and not self.preview.changes
            and not self.preview.provider_ids
            and not self.preview.conflicts
            and not self.preview.rating_confirmation
            and not self.preview.converts_to_cbz
            and self.target.binding.metadata.issues[0].values.content_rating is not None
            and self.issue.values.content_rating is not None
        )


async def prepare_acquired_metadata(
    session: AsyncSession, issue_id: int, *, limit: int, choices: FileMetadataChoices | None = None
) -> PreparedFileMetadata:
    """Use the same evidence for the first write and review of the retained download."""
    return await prepare_file_metadata(
        session,
        issue_id,
        choices=choices,
        check_catalog_count=True,
        automatic_pair=True,
        approved_resource_limit=limit,
    )


async def prepare_file_metadata(
    session: AsyncSession,
    issue_id: int,
    *,
    choices: FileMetadataChoices | None = None,
    approved_resource_limit: int | None = None,
    editor: IssueMetadataEditorReview | None = None,
    propagation_fields: frozenset[str] | None = None,
    expected_series_id: int | None = None,
    check_catalog_count: bool = False,
    automatic_pair: bool = False,
    interactive_review: bool = False,
    expected_file_id: int | None = None,
) -> PreparedFileMetadata:
    """Release the clean read transaction before archive I/O; never fetch providers."""
    if session.new or session.dirty or session.deleted:
        raise ArchiveMetadataBindingError("pending_session_changes")
    held = (
        select(ArchiveMetadataPublication.id)
        .where(
            ArchiveMetadataPublication.active_file_id == LibraryFile.id,
            ArchiveMetadataPublication.state == PublicationState.REVIEW,
        )
        .exists()
        if propagation_fields is not None
        else false()
    )
    targets = select(LibraryFile.id, held).where(LibraryFile.issue_id == issue_id)
    if expected_file_id is not None:
        targets = targets.where(LibraryFile.id == expected_file_id)
    files_for_issue = (await session.execute(targets.limit(2))).all()
    if len(files_for_issue) != 1:
        raise ArchiveMetadataBindingError("target_missing")
    file_id, awaiting_review = files_for_issue[0]
    if awaiting_review:
        raise ArchivePublicationError("propagation_publication_review")
    binding = await read_archive_metadata_binding(
        session, file_id, expected_issue_id=issue_id, allow_conversion_source=True
    )
    from pullbox.services.issue_number_consolidation import pending

    member = binding.metadata.issues[0]
    if pending(member.values, member.baseline):
        raise ArchiveMetadataRenderError("issue_number_review")
    publication = None
    if editor:
        from pullbox.services.issue_library_editor import publication_for_locks

        publication = await publication_for_locks(session, binding.metadata, editor)
        if assignments := editor.subject_assignments:
            from pullbox.services import issue_subject_editor
            from pullbox.services.issue_metadata_editor import custom_issue_value

            await issue_subject_editor.validate(
                session,
                binding.metadata,
                {
                    k: custom_issue_value(k, v)
                    if isinstance(v := editor.edits[k].value, str)
                    else v
                    for k in editor.edits
                    if k in assignments
                },
                assignments,
            )
        if (characters := editor.edits.get("characters")) and characters.cast:
            from pullbox.services import issue_character_editor
            from pullbox.services.issue_metadata_editor import custom_issue_value

            assert isinstance(characters.value, str)
            names = custom_issue_value("characters", characters.value)
            assert isinstance(names, tuple)
            await issue_character_editor.validate(session, issue_id, names, characters.cast)
        if (credit := editor.edits.get("credits")) and credit.billing:
            from pullbox.schemas.metadata_credits import parse_credits
            from pullbox.services import issue_credit_editor
            from pullbox.services.issue_metadata_editor import custom_issue_value

            assert isinstance(credit.value, str)
            await issue_credit_editor.validate(
                session,
                issue_id,
                parse_credits(custom_issue_value("credits", credit.value)),
                credit.billing,
            )
    if expected_series_id is not None and binding.metadata.series.local_id != expected_series_id:
        raise ArchiveMetadataRenderError("approval_changed")
    if (
        editor is not None or propagation_fields is not None
    ) and not binding.file_path.casefold().endswith((".cbz", ".zip")):
        raise ArchiveMetadataBindingError("editor_conversion_required")
    await _require_no_import_owner(session, file_id)
    from pullbox.core.file_safety import get_archive_size_limit_bytes

    limit = await get_archive_size_limit_bytes(session)
    from pullbox.services.direct_metadata_approval import read_direct_metadata_approval

    direct_approval = await read_direct_metadata_approval(session, file_id)
    if approved_resource_limit is not None:
        limit = max(limit, approved_resource_limit)
    await session.commit()
    target = await inspect_archive_metadata_target(binding, allow_conversion_source=True)
    if direct_approval is not None:
        approved_budget = await direct_approval.budget(target.path)
        if approved_budget is not None:
            approved_resource_limit = max(approved_resource_limit or 0, approved_budget)
            limit = max(limit, approved_resource_limit)
    try:
        kind = target.path.suffix.lstrip(".").casefold()
        files = await asyncio.to_thread(
            read_archive_metadata,
            target.path,
            "cbz" if kind == "zip" else kind,
            max_solid_scan_bytes=MAX_METADATA_BYTES if kind in {"cbz", "zip"} else limit,
            inspect_pages=True,
        )
        if any(
            MetadataReadDiagnostic.UNSAFE_ENTRY in member.diagnostics
            for member in (files.comicinfo, files.metroninfo)
        ):
            raise ArchiveMetadataRenderError("unsafe_comicinfo_archive")
        if (
            automatic_pair
            and expected_file_id is not None
            and any(
                MetadataReadDiagnostic.SOLID_SCAN_LIMIT in member.diagnostics
                for member in (files.comicinfo, files.metroninfo)
            )
        ):
            raise ArchiveMetadataRenderError("archive_decompressed_size")
        if files.comicinfo.entry_count > 1 or files.metroninfo.entry_count > 1:
            raise ArchiveMetadataRenderError("comicinfo_layout")
        if isinstance(editor, ManagedIssueReview) and editor.comicinfo_merge:
            from pullbox.services.issue_comicinfo_copies import review_copies

            if (
                kind != "cbz"
                or files.comicinfo.entry_count != 1
                or automatic_pair
                or choices
                or propagation_fields is not None
                or editor.identity_write
                or isinstance(editor, RefreshedIssueReview)
            ):
                raise ArchiveMetadataRenderError("approval_changed")
            result = await asyncio.to_thread(review_copies, target, files, editor, limit)
            await asyncio.to_thread(target.check_unchanged)
            if isinstance(result, PreparedFileMetadata):
                return result
            files = result
        if isinstance(editor, ManagedIssueReview) and editor.identity_write:
            from pullbox.services.issue_provider_id_review import prepare_id_review

            if choices or automatic_pair or propagation_fields is not None:
                raise ArchiveMetadataRenderError("invalid_choice")
            prepared = await asyncio.to_thread(prepare_id_review, target, files, editor)
            await asyncio.to_thread(target.check_unchanged)
            return replace(prepared, approved_resource_limit=approved_resource_limit)

        from pullbox.services.legacy_credit_sync import verified_artist_projection

        if target.binding.verified_collection:
            files = replace(files, verified_collection=True)
        if (
            not (choices and "issue.credits" in choices)
            and not (editor and "credits" in editor.edits)
            and (propagation_fields is None or files.metroninfo.payload)
            and await verified_artist_projection(session, target, files)
        ):
            files = replace(files, legacy_artist_projection=True)
        previous_count = None
        registered_count_digest = None
        count_review = False
        count_needs_checksum = False
        managed = isinstance(editor, ManagedIssueReview) and editor.library_revision
        # An unpaired projection must fall back to full pair review. Hash only on that pass.
        if (propagation_fields is None or files.metroninfo.payload) and (
            check_catalog_count
            or managed
            or (propagation_fields and "issue_count" in propagation_fields)
        ):
            from pullbox.services.catalog_count_sync import inspect_count

            inspection = await inspect_count(session, target, files)
            previous_count = inspection.previous
            registered_count_digest = inspection.registered_digest
            count_needs_checksum = inspection.missing_checksum
            if propagation_fields is not None:
                if previous_count is not None:
                    propagation_fields = propagation_fields | {"issue_count"}
                elif "issue_count" in propagation_fields:
                    raise ArchiveMetadataRenderError("approval_changed")
                else:
                    count_review = inspection.differs
        archive = None
        # Resolve duplicate writers before inheritance validates the selected XML.
        if propagation_fields is None:
            archive = await asyncio.to_thread(
                reconcile_archive_metadata,
                files,
                story_baseline=binding.metadata.issues[0].baseline,
                import_credits=binding.metadata.issues[0].values.credits,
                reviewing_stories=editor is not None
                and "story_titles" in editor.reviewed_xml_fields,
            )
            if (
                interactive_review
                and kind == "cbz"
                and not automatic_pair
                and not choices
                and isinstance(editor, ManagedIssueReview)
                and not isinstance(editor, RefreshedIssueReview)
                and not editor.comicinfo_merge
                and any(
                    item.code == "ambiguous_field" and item.locator == "Writer"
                    for item in archive.comicinfo.diagnostics
                )
            ):
                from pullbox.services.issue_comicinfo_copies import review_copies

                result = await asyncio.to_thread(review_copies, target, files, editor, limit)
                await asyncio.to_thread(target.check_unchanged)
                if isinstance(result, PreparedFileMetadata):
                    return result
                raise ArchiveMetadataRenderError("approval_changed")
        publisher_change = None
        genre_projection = None
        arc_projection = None
        if (
            (propagation_fields is not None or automatic_pair or managed)
            and not (editor and "story_arcs" in editor.edits)
            and not choices
        ):
            from pullbox.services.arc_inheritance import file_arcs

            arc_projection = await file_arcs(
                session,
                target,
                files,
                sync=propagation_fields is None or "story_arcs" in propagation_fields,
            )
        if (
            (propagation_fields is not None or automatic_pair or managed)
            and not (editor and "genres" in editor.edits)
            and not choices
        ):
            from pullbox.services.genre_inheritance import file_genres

            genre_projection = await file_genres(
                session,
                target,
                files,
                sync=propagation_fields is None or "genres" in propagation_fields,
            )
        roster_write = None
        if propagation_fields is not None:
            from pullbox.services.series_metadata_propagation_preview import prepare_projection
            from pullbox.services.series_metadata_propagation_rendering import (
                REPLACEMENTS,
                ProtectedPublicationTitlesError,
            )

            if (
                choices
                or editor is not None
                or not propagation_fields.isdisjoint(REPLACEMENTS.values())
            ):
                raise ArchiveMetadataRenderError("invalid_choice")
            try:
                try:
                    prepared = await asyncio.to_thread(
                        prepare_projection,
                        target,
                        files,
                        propagation_fields,
                        genre_projection,
                        arc_projection,
                    )
                except ArchiveMetadataRenderError as exc:
                    if exc.code != "library_value_conflict" or exc.field == "xml.AgeRating":
                        raise
                    from pullbox.services.managed_appearance_sync import verified_replacements

                    proven, roster_write = await verified_replacements(
                        session, target, files, propagation_fields
                    )
                    if not proven:
                        raise
                    approved = propagation_fields.union(REPLACEMENTS[key] for key in proven)
                    prepared = await asyncio.to_thread(
                        prepare_projection,
                        target,
                        files,
                        approved,
                        genre_projection,
                        arc_projection,
                    )
                    prepared = replace(prepared, managed_replacements=proven)
                if prepared.check_prior_links:
                    from pullbox.services.managed_appearance_sync import (
                        last_managed_write,
                        same_links,
                    )

                    prior = roster_write or await last_managed_write(session, target)
                    if prior and same_links(prior, target):
                        raise ArchiveMetadataRenderError("propagation_pair_required")
                # Let identity verification and unsafe XML take precedence over count review.
                if count_review:
                    raise ArchiveMetadataRenderError(
                        "catalog_count_review", "missing_checksum" if count_needs_checksum else ""
                    )
            except ProtectedPublicationTitlesError:
                # Evidence returned for a blocked preview must belong to the same file and issue.
                await asyncio.to_thread(target.check_unchanged)
                await revalidate_archive_metadata_binding(session, binding)
                raise
        else:
            assert archive is not None
            if managed and not isinstance(editor, RefreshedIssueReview):
                from pullbox.services.publisher_id_review import verified_publisher_change

                publisher_change = await verified_publisher_change(
                    session, binding.metadata, archive
                )
            prepared = await asyncio.to_thread(
                _prepare,
                target,
                archive,
                choices or {},
                editor,
                publisher_change=publisher_change,
                genre_projection=genre_projection,
                arc_projection=arc_projection,
                publication=publication,
                previous_count=previous_count,
                automatic_pair=automatic_pair,
            )
        from pullbox.services.registered_binding import (
            FORMAT_EVIDENCE,
            FORMAT_PATHS,
            inspect_binding,
            verified_edition_source,
        )
        from pullbox.services.series_title_sync import TITLE_PATHS, inspect_title

        paired_date = False
        date_review = next(
            (c for c in prepared.preview.conflicts if c.key == "issue.cover_date"), None
        )
        if (
            (managed or automatic_pair)
            and not propagation_fields
            and not (editor and {"cover_date", "store_date"}.intersection(editor.edits))
            and date_review
        ):
            from pullbox.services.cover_date_sync import verified_cover_date

            paired_date = await verified_cover_date(
                session, target, files, review=date_review if managed else None
            )
        title_conflict = any(c.key == "series.title" for c in prepared.preview.conflicts)
        verified_title, from_import = None, False
        title_selected = (choices and "series.title" in choices) or (
            isinstance(editor, ManagedIssueReview) and "series.title" in editor.series_choices
        )
        repairs: frozenset[str] = frozenset()
        credit_write = None
        additions: list[str] = []
        file_credits: tuple[MetadataCredit, ...] = ()
        reviewable = (managed or automatic_pair) and not isinstance(editor, RefreshedIssueReview)
        unresolved: set[str] = {c.key for c in prepared.preview.conflicts if not c.fill_source}
        binding_proof = None
        edition_source = None
        if (
            (managed or automatic_pair or propagation_fields)
            and "series.series_type" not in (choices or {})
            and not (
                isinstance(editor, ManagedIssueReview)
                and "series.series_type" in editor.series_choices
            )
            and not (editor and FORMAT_EVIDENCE.intersection(editor.edits))
            and (
                "series.series_type" in unresolved
                or any(c.field in FORMAT_PATHS and c.before for c in prepared.preview.changes)
            )
        ):
            binding_proof = await inspect_binding(session, target, files)
            if (
                not binding_proof
                and kind == "cbz"
                and (reviewable or (propagation_fields and check_catalog_count))
            ):
                evidence = archive
                if evidence is None:
                    evidence = await asyncio.to_thread(reconcile_archive_metadata, files)
                edition_source = await verified_edition_source(session, target, evidence)
                if edition_source and propagation_fields:
                    # The series projection cannot represent a file-only format.
                    raise ArchiveMetadataRenderError("propagation_pair_required")
        if (
            archive is not None
            and kind in {"cbz", "zip"}
            and reviewable
            and unresolved.intersection({"issue.description", "xml.AgeRating", "issue.credits"})
        ):
            edits = editor.edits if editor else ()
            if unresolved.intersection({"issue.description", "xml.AgeRating"}):
                repairs = await verified_repairs(
                    session, binding.metadata, archive, unresolved, edits
                )
            if "issue.credits" in unresolved and "credits" not in edits:
                from pullbox.services.legacy_credit_sync import verified_credit_output

                previous = archive.metroninfo.issue.credits
                if previous:
                    proposed = await asyncio.to_thread(
                        additive_credits, binding.metadata, archive, prepared.issue
                    )
                    if proposed:
                        credit_write = await verified_credit_output(session, target, previous)
                    if credit_write:
                        additions = proposed
                else:
                    additions = await asyncio.to_thread(
                        comicinfo_credit_additions, binding.metadata, archive, prepared.issue
                    )
                if additions:
                    repairs = repairs | {"issue.credits"}
                else:
                    file_credits = await verified_file_credits(
                        session, binding.metadata, archive, prepared.issue
                    )
                    if file_credits:
                        repairs = repairs | {"issue.credits"}
        # A credit or publisher conflict can hide a title correction until the preview is rebuilt.
        # Publisher aliases must see the same verified title as the final render.
        if not title_selected and (
            title_conflict
            or additions
            or file_credits
            or (
                automatic_pair
                and archive is not None
                and not files.metroninfo.entry_count
                and archive.comicinfo.series.title != binding.metadata.series.values.title
                and identified_comicinfo(binding.metadata, archive, prepared.issue)
            )
            or any(c.before and c.field in TITLE_PATHS for c in prepared.preview.changes)
        ):
            verified_title, from_import = await inspect_title(session, target, files)
            if verified_title:
                files = replace(files, verified_series_title=verified_title)
                if archive is not None:
                    archive = replace(archive, files=files)
        if (
            (managed or automatic_pair or propagation_fields)
            and "series.publisher" not in (choices or {})
            and not (
                isinstance(editor, ManagedIssueReview)
                and "series.publisher" in editor.series_choices
            )
            and (
                "series.publisher" in unresolved
                or any(c.field in PUBLISHER_PATHS and c.before for c in prepared.preview.changes)
            )
        ):
            from pullbox.services.publisher_registry import publisher_names

            if archive is None:
                publisher_evidence = await asyncio.to_thread(
                    reconcile_archive_metadata,
                    files,
                    story_baseline=binding.metadata.issues[0].baseline,
                )
            else:
                publisher_evidence = archive
            if await asyncio.to_thread(
                verified_publisher_alias,
                binding.metadata,
                publisher_evidence,
                prepared.series,
                prepared.issue,
                await publisher_names(session),
            ):
                if propagation_fields is not None:
                    prepared = replace(
                        prepared,
                        comicinfo_corrections=prepared.comicinfo_corrections | {"series.publisher"},
                    )
                else:
                    repairs = repairs | {"series.publisher"}
        replacements: frozenset[str] = frozenset()
        if archive is not None and (automatic_pair or isinstance(editor, RefreshedIssueReview)):
            candidates = frozenset(
                key
                for key, xml_field in EDITOR_XML_FIELDS.items()
                if key in MANAGED_LIST_FIELDS
                and xml_field in unresolved
                and (
                    automatic_pair
                    or (isinstance(editor, RefreshedIssueReview) and key in editor.refreshed_fields)
                )
                and getattr(prepared.issue.values, key)
                == getattr(binding.metadata.issues[0].values, key)
            )
            if candidates:
                from pullbox.services.managed_appearance_sync import verified_replacements

                replacements, roster_write = await verified_replacements(
                    session, target, files, candidates
                )
                repairs = repairs.union(f"issue.{key}" for key in replacements)
        # Rebuild a blocked preview once, with the independently checked corrections.
        if binding_proof and archive is not None:
            repairs = repairs | {"series.series_type"}
        if archive is not None and (
            edition_source or paired_date or repairs or (verified_title and title_conflict)
        ):
            prepared = await asyncio.to_thread(
                _prepare,
                target,
                archive,
                choices or {},
                editor,
                publisher_change=publisher_change,
                genre_projection=genre_projection,
                arc_projection=arc_projection,
                publication=publication,
                previous_count=previous_count,
                automatic_pair=automatic_pair,
                paired_date=paired_date,
                edition_source=edition_source,
                repairs=repairs,
                file_credits=file_credits,
            )
            prepared.preview.credit_additions = additions
            if date_review and date_review.note:
                for row in prepared.preview.conflicts:
                    if row.key == date_review.key:
                        row.note = date_review.note
                        row.recommended_source = date_review.recommended_source
            if file_credits:
                prepared = replace(prepared, file_credits=file_credits)
                prepared.preview.verified_credit_additions = [
                    f"{c.name} ({c.role})" for c in file_credits
                ]
            if replacements:
                prepared = replace(prepared, managed_replacements=replacements)
            if prepared.verified_id_fields and (roster_write or credit_write):
                from pullbox.services.managed_appearance_sync import prior_link_additions

                retained = frozenset[str]()
                if roster_write:
                    retained = prior_link_additions(roster_write, target, replacements)
                if credit_write and not prepared.preview.credit_removals:
                    retained |= prior_link_additions(credit_write, target, frozenset({"credits"}))
                prepared = replace(prepared, prior_link_additions=retained)
            if "issue.notes" in repairs:
                prepared.preview.verified_repair = "summary_note"
            elif RATING_REPAIRS.intersection(repairs):
                prepared.preview.verified_repair = (
                    "mature_rating"
                    if prepared.issue.values.age_rating == SharedAgeRating.MATURE
                    else "embedded_rating"
                )
        if count_needs_checksum:
            for conflict in prepared.preview.conflicts:
                if conflict.key == "series.issue_count" and not conflict.selected:
                    conflict.note = COUNT_CHECKSUM_REVIEW
        if binding_proof and prepared.preview.ready:
            # A new file, changed provider link or lost proof requires a new preview.
            key = hashlib.sha256((prepared.preview.review_key + binding_proof).encode()).hexdigest()
            prepared = replace(
                prepared,
                binding_proof=binding_proof,
                preview=prepared.preview.model_copy(update={"review_key": key}),
            )
        prepared = replace(
            prepared,
            genre_projection=genre_projection,
            arc_projection=arc_projection,
            approved_resource_limit=approved_resource_limit,
            previous_catalog_count=previous_count,
            registered_count_digest=registered_count_digest,
            legacy_artist_projection=files.legacy_artist_projection,
            verified_series_title=verified_title,
            title_from_import=from_import,
        )
    except (ArchiveMetadataRenderError, ArchiveMetadataBindingError) as exc:
        if not (
            interactive_review
            and files.comicinfo.entry_count <= 1
            and exc.code in {"unverified_identity", "identity_conflict", "metadata_requires_review"}
            and isinstance(editor, ManagedIssueReview)
            and not editor.comicinfo_merge
            and editor.library_revision
            and not editor.edits
            and not editor.file_revision
            and not editor.identity_write
        ):
            raise
        from pullbox.services.issue_provider_id_review import prepare_id_review

        # Assembly can reject conflicting identities before rendering. Do not
        # relabel unrelated assembly failures as provider ID problems.
        try:
            prepared = await asyncio.to_thread(prepare_id_review, target, files, editor)
        except ValueError:
            raise exc from None
    except (ArchiveError, BadZipFile) as exc:
        raise ArchiveMetadataBindingError("archive_unreadable") from exc
    if propagation_fields is None and prepared.preview.ready:
        from pullbox.services.metadata_credits import check_archive_credits

        await check_archive_credits(
            session,
            issue_id,
            binding.metadata.issues[0].values.credits,
            prepared.issue.values.credits,
        )
    if prepared.verified_gap_fields or prepared.embedded_fills:
        from pullbox.services.rescan_checksums import current_digest

        file = await session.get(LibraryFile, file_id)
        digest = await current_digest(session, file) if file and file.issue_id == issue_id else None
        await session.commit()
        if digest and digest == await verified_source_digest(target):
            prepared = replace(prepared, gap_digest=digest)
            if prepared.embedded_fills:
                key = hashlib.sha256((prepared.preview.review_key + digest).encode()).hexdigest()
                prepared = replace(
                    prepared, preview=prepared.preview.model_copy(update={"review_key": key})
                )
        else:
            prepared = replace(
                prepared, verified_gap_fields=frozenset(), embedded_fills=frozenset()
            )
    await asyncio.to_thread(target.check_unchanged)
    return prepared


async def _require_no_import_owner(session: AsyncSession, file_id: int) -> None:
    await require_unowned_metadata_file(session, file_id)


def _fields(payload: bytes | None) -> dict[str, str]:
    if payload is None:
        return {}
    # Rendering validated the bounded XML before this display-only projection.
    root = ET.fromstring(payload)
    result: dict[str, str] = {}

    def visit(node: ET.Element, path: str) -> None:
        if node.text and node.text.strip():
            result[path] = node.text.strip()
        for key, value in sorted(node.attrib.items()):
            result[path + "/@" + key] = value
        counts: dict[str, int] = {}
        for child in node:
            counts[child.tag] = counts.get(child.tag, 0) + 1
            visit(child, f"{path}/{child.tag}[{counts[child.tag]}]")

    visit(root, root.tag)
    return result


def _for_render(
    snapshot: MetadataSnapshot,
    corrections: frozenset[str],
    editor: IssueMetadataEditorReview | None = None,
) -> MetadataSnapshot:
    # The renderer requires explicit authority to replace embedded values. Grant it
    # for this render only; publication must persist the actual refresh locks.
    prefix = f"{snapshot.entity_kind.value}."
    unlocked = {key.removeprefix(prefix) for key in corrections if key.startswith(prefix)}
    if "content_rating" in unlocked and snapshot.values.content_rating:
        # Use the checked library translation for this render only. Unlike a
        # reviewed XML override, filling a gap must not pin an independent rating.
        projected = snapshot.values.content_rating.file_rating
        assert projected
        origin = FieldOrigin(
            field="age_rating",
            domain=field_domain(snapshot.entity_kind, "age_rating"),
            user_override=True,
            observed_at=datetime.now(UTC),
        )
        snapshot = snapshot.model_copy(
            update={
                "values": snapshot.values.model_copy(update={"age_rating": projected}),
                "origins": (*[o for o in snapshot.origins if o.field != "age_rating"], origin),
            }
        )
    if editor and editor.library_revision:
        unlocked.update(
            key
            for key, edit in editor.edits.items()
            if key in (*ISSUE_EDITOR_FIELDS, "age_rating")
            and edit.protect is False
            and edit.source != "reset"
        )
        if isinstance(editor, RefreshedIssueReview):
            # A refresh alone cannot authorize replacement of an existing list.
            unlocked.update(set(editor.refreshed_fields).difference(MANAGED_LIST_FIELDS))
    if not unlocked:
        return snapshot
    origins = tuple(
        origin.model_copy(
            update={
                "user_override": True,
                "provider_managed": False,
                "source": None,
                "publisher_brands": (),
                "source_updated_at": None,
                "embedded_documents": (),
            }
        )
        if origin.field in unlocked
        else origin
        for origin in snapshot.origins
    )
    return snapshot.model_copy(update={"origins": origins})


def equivalent_format_change(
    metadata: SeriesRefreshState, comicinfo: str | None, metroninfo: str | None
) -> tuple[str, str] | None:
    """Approve only the exact spelling change corroborated by Metron and the library."""
    if not comicinfo:
        return None
    kind = "standard" if comicinfo == "Series" else COMICINFO_FORMAT_ALIASES.get(comicinfo)
    label = archive_format_label(kind)
    if (
        not label
        or metroninfo not in (kind, label)
        or metadata.series.values.series_type != kind
        or metadata.series.values.archive_format
        or {"series_type", "archive_format"}.intersection(metadata.series.overrides)
    ):
        return None
    return comicinfo, label


def preserve_edition_format(
    metadata: SeriesRefreshState, comicinfo: str | None, metroninfo: str | None
) -> bool:
    """Agreed edition labels are more specific than an unpinned standard series."""
    return (
        metadata.series.values.series_type == "standard"
        and not metadata.series.values.archive_format
        and not {"series_type", "archive_format"}.intersection(metadata.series.overrides)
        and comicinfo in {"Limited Series", "Digital Chapter"}
        and metroninfo == comicinfo
    )


def review_metadata_pair(
    metadata: SeriesRefreshState,
    files: ArchiveMetadataFiles,
    archive: ArchiveMetadataReconciliation,
    series: MetadataSnapshot,
    issue: MetadataSnapshot,
    primary: ExternalIdentityRef | None,
    choices: FileMetadataChoices,
    editor: IssueMetadataEditorReview | None,
    *,
    managed_editor: bool = False,
    allow_cleanup: bool = False,
    verified_summary: bool = False,
    verified_file_format: bool = False,
    publication: PublicationRead | None = None,
    preserve_genre_variants: bool = False,
    genre_projection: GenreProjection | None = None,
    arc_projection: ArcProjection | None = None,
    publisher_id_removal: PublisherIdRemoval | None = None,
    fill_rating: bool = False,
    sync_conflicts: frozenset[str] = frozenset(),
    corrections: frozenset[str] = frozenset(),
    file_credits: tuple[MetadataCredit, ...] = (),
    roots: tuple[ET.Element, ET.Element] | None = None,
) -> tuple[
    MetadataSnapshot,
    MetadataSnapshot,
    list[IssueMetadataEditorField],
    list[FileMetadataConflict],
    SharedXmlChoices,
    RenderedArchiveMetadata | None,
    IssueMetadataEditorReview | None,
]:
    """Review descriptive fields without requiring ownership of the source archive."""
    editor_fields: list[IssueMetadataEditorField] = []
    if editor is not None:
        from pullbox.services.issue_metadata_editor import prepare_issue_editor

        if any(not key.startswith("series.") for key in choices):
            raise ArchiveMetadataRenderError("invalid_choice")
        file_language = archive_language_code(series.values.language)
        series, issue, editor_fields, editor = prepare_issue_editor(
            metadata, archive, series, issue, files, editor, publication=publication
        )
        managed_review = (
            managed_editor
            and isinstance(editor, ManagedIssueReview)
            and bool(editor.library_revision)
        )
        if managed_review:
            series = file_series_values(series, issue, archive)
        # Assembly already excludes protected blanks and conflicting file values.
        # Only a bound, issue-only save may retain this comic's language.
        if managed_review and not series.values.language and file_language:
            series = series.model_copy(
                update={"values": series.values.model_copy(update={"language": file_language})}
            )
        reviewed_series, _, conflicts = review_metadata_fields(
            metadata,
            archive,
            series,
            issue,
            choices,
            managed_format_choice=managed_review,
        )
        if isinstance(editor, RefreshedIssueReview):
            # The pre-refresh pair was verified to agree. Never resolve other fields.
            conflicts = [
                c
                for c in conflicts
                if c.key.removeprefix("issue.") not in editor.refreshed_fields
                or not c.key.startswith("issue.")
            ]
        if choices:
            series = reviewed_series
        chosen_values = {
            f"issue.{field}" for field, edit in editor.edits.items() if edit.source != "reset"
        }
        conflicts = [conflict for conflict in conflicts if conflict.key not in chosen_values]
    else:
        series, issue, conflicts = review_metadata_fields(
            metadata, archive, series, issue, choices, managed_format_choice=verified_file_format
        )
    if corrections:
        issue = apply_repairs(issue, archive, corrections, file_credits)
        conflicts = [c for c in conflicts if c.key not in corrections]
        for row in editor_fields:
            if row.key in corrections:
                row.differs = False
    shared_choices = shared_xml_choices(choices)
    reviewed_xml_fields = repair_fields(corrections)
    if editor:
        reviewed_xml_fields |= editor.reviewed_xml_fields
    ci, mi = roots or preserved_roots(files, allow_price_review=editor is not None)
    preserve_hidden_fields = isinstance(editor, ManagedIssueReview)
    file_rating = comicinfo_only_rating(ci, mi)
    if fill_rating and file_rating is not None:
        issue = fill_content_rating(
            metadata.issues[0], issue, file_rating, conflicts, editor_fields if editor else None
        )
    shared_conflicts = review_preserved_roots(
        ci,
        mi,
        shared_choices,
        preserve_tags=preserve_hidden_fields and "tags" not in reviewed_xml_fields,
        genre_context=issue if preserve_genre_variants else None,
        editor=editor is not None,
        content_rating=issue.values.content_rating,
        approved_rating=issue.values.age_rating,
    )
    if "age_rating" in reviewed_xml_fields:
        shared_conflicts = [c for c in shared_conflicts if c.key != "xml.AgeRating"]
    for field, xml_key in EDITOR_XML_FIELDS.items():
        if field in sync_conflicts and not any(c.key == xml_key for c in shared_conflicts):
            shared_conflicts.append(
                FileMetadataConflict(
                    key=xml_key,
                    label="Cover prices"
                    if field == "prices"
                    else field.replace("_", " ").capitalize(),
                    options=[],
                )
            )
    for editor_field, key in EDITOR_XML_FIELDS.items() if editor else ():
        if editor_field in reviewed_xml_fields:
            shared_conflicts = [c for c in shared_conflicts if c.key != key]
            continue
        if preserve_hidden_fields and editor_field in HIDDEN_ISSUE_XML_FIELDS:
            continue
        row = next(f for f in editor_fields if f.key == f"issue.{editor_field}")
        if (
            row.reset_only
            and editor is not None
            and editor_field in editor.edits
            and editor.edits[editor_field].source == "reset"
        ):
            continue  # No XML selection is needed to relinquish this override.
        embedded = {o.source: o.value for o in row.options if o.source != "library"}
        missing_publisher = (
            editor_field == "imprint" and not series.values.publisher and any(embedded.values())
        )
        incompatible = (
            editor_field != "community_rating"
            and editor_field not in SINGLE_DOCUMENT
            and any(not o.selectable for o in row.options)
            and (embedded.get("ComicInfo.xml") != embedded.get("MetronInfo.xml"))
            and not (
                editor_field == "age_rating"
                and (
                    paired_rating(
                        embedded.get("ComicInfo.xml"),
                        embedded.get("MetronInfo.xml"),
                        issue.values.age_rating,
                        issue.values.content_rating,
                    )
                    or (file_rating is not None and file_rating == issue.values.content_rating)
                )
            )
        )
        if ((row.overridden and row.differs) or incompatible or missing_publisher) and not any(
            c.key == key for c in shared_conflicts
        ):
            destination = SINGLE_DOCUMENT.get(editor_field, "both documents")
            shared_conflicts.append(
                FileMetadataConflict(
                    key=key,
                    label=row.label,
                    options=[],
                    note=row.reason
                    if missing_publisher or not row.editable
                    else f"Select {row.label} to choose the value to write to {destination}.",
                )
            )
    if managed_editor:
        from pullbox.services.issue_reference_pages import with_reference_pages

        link_edit = editor.edits.get("web_links") if editor else None
        issue = with_reference_pages(
            metadata.issues[0], issue, link_edit.primary_provider if link_edit else None
        )
    conflicts.extend(shared_conflicts)
    preserved_summaries = None
    summary = next((c for c in conflicts if c.key == "issue.description"), None)
    if (
        allow_cleanup
        and summary
        and not summary.selected
        and not any(c.key == "xml.Notes" for c in shared_conflicts)
        and issue.values.description == metadata.issues[0].values.description
    ):
        # Run the same protected-field and source checks for automatic sync and the editor.
        from pullbox.services.issue_metadata_editor import (
            issue_library_revision,
            prepare_issue_editor,
        )

        fields = editor_fields
        if not fields:
            _, _, fields, _ = prepare_issue_editor(
                metadata,
                archive,
                series,
                issue,
                files,
                ManagedIssueReview(library_revision=issue_library_revision(metadata)),
                publication=publication,
            )
        member = metadata.issues[0]
        suggest_sync_choices(
            [summary],
            fields,
            member.overrides,
            archive=archive,
            comicvine_id=member.comicvine_id,
            comicvine_markers=comicvine_note_markers(
                series, archive_issue_identities(issue.identities)
            ),
            verified_summary=verified_summary,
        )
        if summary.summary_cleanup:
            preserved_summaries = (ci.findtext("Summary"), mi.findtext("Summary"))
        elif not editor:
            summary.fill_source = None
    if any(
        item.key in {"xml.Prices", "xml.Stories", "xml.AgeRating"} and item.selected is None
        for item in shared_conflicts
    ):
        return series, issue, editor_fields, conflicts, shared_choices, None, editor
    ready = all(item.selected is not None or item.summary_cleanup is not None for item in conflicts)
    try:
        rendered = render_archive_metadata(
            _for_render(series, corrections),
            _for_render(issue, corrections, editor) if managed_editor else issue,
            files,
            primary_identity=primary,
            previous_series=metadata.series.baseline,
            previous_issue=metadata.issues[0].baseline,
            shared_choices=shared_choices,
            preserve_genre_variants=preserve_genre_variants,
            preserved_summaries=preserved_summaries,
            preserve_hidden_fields=preserve_hidden_fields,
            genre_projection=genre_projection,
            arc_projection=arc_projection,
            reviewed_xml_fields=reviewed_xml_fields,
            publisher_id_removal=publisher_id_removal,
        )
    except ArchiveMetadataRenderError as exc:
        if (
            editor is not None
            and exc.code == "invalid_price"
            and "prices" not in reviewed_xml_fields
        ):
            if not any(c.key == "xml.Prices" for c in conflicts):
                conflicts.append(
                    FileMetadataConflict(
                        key="xml.Prices",
                        label="Cover prices",
                        options=[],
                        note=file_metadata_error(exc),
                    )
                )
            ready = False
        arc_issue = (
            editor is not None
            and "story_arcs" not in reviewed_xml_fields
            and exc.field in {"StoryArc", "StoryArcNumber"}
            and exc.code == "unsupported_content"
        )
        if (
            ready
            or (
                exc.code != "unreconciled_field"
                and not arc_issue
                and not (
                    editor
                    and (
                        exc.code
                        in {"rating_override_changed", "label_override_changed", "invalid_price"}
                        or (
                            exc.code == "publisher_required"
                            and "imprint" not in reviewed_xml_fields
                        )
                    )
                )
            )
            or not any(
                item.key.split(".")[1] == ("StoryArc" if arc_issue else exc.field)
                for item in conflicts
                if item.selected is None
            )
        ):
            raise
        rendered = None
    return (
        series,
        issue,
        editor_fields,
        conflicts,
        shared_choices,
        rendered if ready else None,
        editor,
    )


_EDITOR_XML_PATHS = {
    "ComicInfo/Title[1]": "title",
    "MetronInfo/Stories[1]/Story[1]": "title",
    "ComicInfo/Summary[1]": "description",
    "MetronInfo/Summary[1]": "description",
    "ComicInfo/Notes[1]": "notes",
    "ComicInfo/MainCharacterOrTeam[1]": "main_character_or_team",
    "ComicInfo/BlackAndWhite[1]": "black_and_white",
    "ComicInfo/AlternateSeries[1]": "alternate_series",
    "ComicInfo/SeriesGroup[1]": "series_groups",
    "ComicInfo/Genre[1]": "genres",
    "ComicInfo/StoryArc[1]": "story_arcs",
    "ComicInfo/StoryArcNumber[1]": "story_arcs",
    "ComicInfo/Tags[1]": "tags",
    "ComicInfo/Characters[1]": "characters",
    "ComicInfo/Teams[1]": "teams",
    "ComicInfo/Locations[1]": "locations",
    "ComicInfo/AlternateNumber[1]": "alternate_number",
    "ComicInfo/AlternateCount[1]": "alternate_count",
    "ComicInfo/Manga[1]": "manga",
    "ComicInfo/Review[1]": "review",
    "MetronInfo/Notes[1]": "notes",
    "MetronInfo/AlternativeNumber[1]": "alternative_number",
    "MetronInfo/CollectionTitle[1]": "collection_title",
    "MetronInfo/MangaVolume[1]": "manga_volume",
    "ComicInfo/Imprint[1]": "imprint",
    "MetronInfo/Publisher[1]/Imprint[1]": "imprint",
    "ComicInfo/Year[1]": "cover_date",
    "ComicInfo/Month[1]": "cover_date",
    "ComicInfo/Day[1]": "cover_date",
    "MetronInfo/CoverDate[1]": "cover_date",
    "MetronInfo/StoreDate[1]": "store_date",
    "ComicInfo/AgeRating[1]": "content_rating",
    "MetronInfo/AgeRating[1]": "content_rating",
    "ComicInfo/GTIN[1]": "gtin",
    "MetronInfo/GTIN[1]/ISBN[1]": "isbn",
    "MetronInfo/GTIN[1]/UPC[1]": "upc",
    **{f"ComicInfo/{role}[1]": "credits" for role in COMICINFO_ROLES},
}


def measured_page_change(change: FileMetadataChange, pages: int | None) -> bool:
    return (
        pages is not None
        and pages > 0
        and change.field in {"ComicInfo/PageCount[1]", "MetronInfo/PageCount[1]"}
        and change.after == str(pages)
    )


def _only_requested_changes(
    editor: IssueMetadataEditorReview,
    fields: list[IssueMetadataEditorField],
    changes: list[FileMetadataChange],
    *,
    verified_collection: bool = False,
) -> bool:
    """Unknown paths, document additions and incidental repairs need explicit review."""
    allowed = set(LIBRARY_ISSUE_FIELDS)
    if "content_rating" in editor.edits:
        allowed.add("age_rating")  # Only derived on the server, never in a library request.
    if not editor.edits or not editor.edits.keys() <= allowed:
        return False
    requested: set[str] = {
        key for key, edit in editor.edits.items() if edit.source in {"custom", "clear"}
    }
    if "age_rating" in editor.edits:
        requested.add("content_rating")
    else:
        requested.discard("content_rating")
    edited = {f"issue.{key}" for key in editor.edits}
    if any(row.differs and row.key in edited for row in fields):
        return False
    if verified_collection and "title" in requested:
        requested.add("collection_title")
    return xml_changes_match(requested, changes)


def xml_issue_field(change: FileMetadataChange, *, story_titles: bool = True) -> str | None:
    field = _EDITOR_XML_PATHS.get(change.field)
    if story_titles and re.fullmatch(r"MetronInfo/Stories\[1\]/Story\[\d+\]", change.field):
        return "story_titles"
    if re.fullmatch(r"MetronInfo/Arcs\[1\]/Arc\[\d+\]/(?:Name|Number)\[1\]", change.field):
        return "story_arcs"
    if re.fullmatch(r"MetronInfo/Genres\[1\]/Genre\[\d+\]", change.field):
        return "genres"
    if re.fullmatch(r"MetronInfo/Tags\[1\]/Tag\[\d+\]", change.field):
        return "tags"
    if re.fullmatch(r"MetronInfo/Characters\[1\]/Character\[\d+\]", change.field):
        return "characters"
    if re.fullmatch(r"MetronInfo/Teams\[1\]/Team\[\d+\]", change.field):
        return "teams"
    if re.fullmatch(r"MetronInfo/Locations\[1\]/Location\[\d+\]", change.field):
        return "locations"
    if re.fullmatch(
        r"MetronInfo/Universes\[1\]/Universe\[\d+\]/(?:Name|Designation)\[1\]", change.field
    ):
        return "universes"
    if re.fullmatch(r"MetronInfo/Prices\[1\]/Price\[\d+\](?:/@country)?", change.field):
        return "prices"
    if re.fullmatch(
        r"MetronInfo/Credits\[1\]/Credit\[\d+\]/(?:Creator\[1\]|Roles\[1\]/Role\[\d+\])",
        change.field,
    ):
        return "credits"
    return field


def xml_changes_match(requested: set[str], changes: list[FileMetadataChange]) -> bool:
    return all(
        xml_issue_field(change, story_titles="story_titles" in requested) in requested
        for change in changes
    )


def equivalent_comicinfo_alias_changes(old: dict[str, str], new: dict[str, str]) -> frozenset[str]:
    # Rendering has rejected ambiguous nodes. Prove the original text survives
    # in the canonical tag before truncating the display values.
    equivalent = set()
    for alias, canonical in COMICINFO_ALIASES.items():
        source, target = f"ComicInfo/{alias}[1]", f"ComicInfo/{canonical}[1]"
        if (
            source in old
            and source not in new
            and old[source] == new.get(target)
            and (target not in old or old[target] == old[source])
        ):
            equivalent.add(source)
            if target not in old:
                equivalent.add(target)
    return frozenset(equivalent)


def _xml_changes(
    files: ArchiveMetadataFiles, rendered: RenderedArchiveMetadata
) -> tuple[list[FileMetadataChange], frozenset[str], dict[str, dict[str, str]]]:
    changes = []
    outputs = {}
    equivalent: frozenset[str] = frozenset()
    pairs = (
        ("ComicInfo.xml", files.comicinfo.payload, rendered.comicinfo),
        ("MetronInfo.xml", files.metroninfo.payload, rendered.metroninfo),
    )
    for name, previous, output in pairs:
        old, new = _fields(previous), _fields(output)
        # A review needs both final values, even if one was unchanged or the diff is capped.
        outputs[name] = new
        if name == "ComicInfo.xml":
            equivalent = equivalent_comicinfo_alias_changes(old, new)
        for field in sorted(old.keys() | new.keys()):
            if old.get(field) != new.get(field):
                changes.append(
                    FileMetadataChange(
                        document=name,
                        field=field,
                        before=old[field][:500] if field in old else None,
                        after=new[field][:500] if field in new else None,
                    )
                )
        if previous is None:
            changes.insert(
                0,
                FileMetadataChange(
                    document=name, field="Document", before=None, after="Add reconciled metadata"
                ),
            )
    return changes, equivalent, outputs


def preview_xml_changes(
    files: ArchiveMetadataFiles, rendered: RenderedArchiveMetadata
) -> list[FileMetadataChange]:
    changes, _, _ = _xml_changes(files, rendered)
    return changes[:200]


def verified_reference_fields(
    files: ArchiveMetadataFiles, issue: MetadataSnapshot, rendered: RenderedArchiveMetadata
) -> frozenset[str]:
    """Authorize only a reproducible provider projection, never a truncated preview value."""
    if not issue.reference_pages:
        return frozenset()
    from pullbox.services.archive_metadata_links import project_issue_pages

    try:
        ci, mi = preserved_roots(files, allow_price_review=True)
        previous_primary = {
            f"MetronInfo/URLs[1]/URL[{index}]/@primary"
            for index, node in enumerate(mi.findall("URLs/URL"), 1)
            if node.get("primary") in {"1", "true"}
            and any(page.matches((node.text or "").strip()) for page in issue.reference_pages)
        }
        project_issue_pages(ci, mi, issue.reference_pages)
    except ValueError:
        return frozenset()
    fields: set[str] = set()
    for root, payload, path in (
        (ci, rendered.comicinfo, "ComicInfo/Web[1]"),
        (mi, rendered.metroninfo, "MetronInfo/URLs[1]/"),
    ):
        expected = _fields(ET.tostring(root, encoding="utf-8"))
        actual = _fields(payload)
        keys = {key for key in expected.keys() | actual.keys() if key.startswith(path)}
        if all(expected.get(key) == actual.get(key) for key in keys):
            fields.update(keys)
            # A moved primary attribute is absent from both post-projection key sets.
            if root is mi and any(
                node.get("primary") in {"1", "true"}
                and any(
                    page.primary and page.matches((node.text or "").strip())
                    for page in issue.reference_pages
                )
                for node in mi.findall("URLs/URL")
            ):
                fields.update(previous_primary)
    return frozenset(fields)


def _verified_story_fill(
    original: ET.Element, rendered: RenderedArchiveMetadata, titles: tuple[str, ...]
) -> frozenset[str]:
    """Prove an empty list was filled from the saved titles, not a truncated preview."""
    path = METRON_TITLE_LISTS["story_titles"]
    try:
        if embedded_metron_titles(original, path):
            return frozenset()
        if embedded_metron_titles(ET.fromstring(rendered.metroninfo), path) != titles:
            return frozenset()
    except ValueError:
        return frozenset()
    return frozenset(f"MetronInfo/Stories[1]/Story[{i}]" for i in range(1, len(titles) + 1))


def _verified_list_spacing(
    state: SeriesRefreshState,
    archive: ArchiveMetadataReconciliation,
    issue: MetadataSnapshot,
    changes: list[FileMetadataChange],
    metron: dict[str, str],
    *,
    paired: bool = False,
) -> frozenset[str]:
    """Only mirror the same ordered names, never infer how a quoted name splits."""
    if bool(archive.files.metroninfo.entry_count) != paired or not identified_comicinfo(
        state, archive, issue
    ):
        return frozenset()
    member = state.issues[0]
    verified = set()
    original = _fields(archive.files.metroninfo.payload) if paired else {}
    for tag in ("Characters", "Teams", "Genre") if paired else ("Characters", "Teams"):
        field = "genres" if tag == "Genre" else tag.lower()
        path = f"ComicInfo/{tag}[1]"
        change = next((c for c in changes if c.field == path), None)
        if (
            not change
            or not change.before
            or not change.after
            or max(len(change.before), len(change.after)) >= 500
            or '"' in change.before
            or field in member.overrides
            or (
                member.baseline
                and any(o.field == field and o.user_override for o in member.baseline.origins)
            )
        ):
            continue
        names = tuple(part.strip(" ") for part in change.before.split(","))
        if (
            not all(names)
            or len({name.casefold() for name in names}) != len(names)
            or ", ".join(names) != change.after
            or getattr(member.values, field) not in (None, names)
            or getattr(issue.values, field) not in (None, names)
        ):
            continue
        group = field.title()
        prefix = f"MetronInfo/{group}[1]/{group[:-1]}["
        expected = {f"{prefix}{i}]": name for i, name in enumerate(names, 1)}
        if all(
            {k: v for k, v in doc.items() if k.startswith(prefix)} == expected
            for doc in ((original, metron) if paired else (metron,))
        ):
            verified.add(path)
    return frozenset(verified)


def _only_verified_id_additions(
    mi: ET.Element, verified: tuple[ExternalIdentityRef, ...], changes: list[FileMetadataChange]
) -> bool:
    """Prove the complete IDS group only appends missing IDs to an identified comic."""
    if not changes or any(c.document != "MetronInfo.xml" or c.before is not None for c in changes):
        return False
    existing = mi.findall("IDS/ID")
    if [n.get("primary") for n in existing if n.get("primary") in {"true", "1"}] != ["true"]:
        return False
    verified = archive_issue_identities(verified)
    missing = {_SOURCES[ref.namespace]: ref.external_id for ref in verified}
    for node in existing:
        if missing.pop(node.get("source", ""), None) != (node.text or "").strip():
            return False
    if len(changes) != 2 * len(missing):
        return False
    # Require both halves at the same new index. No primary edits or replacements.
    additions = {change.field: change.after for change in changes}
    for index in range(len(existing) + 1, len(verified) + 1):
        key = f"MetronInfo/IDS[1]/ID[{index}]"
        source = additions.get(key + "/@source")
        if not source or source not in missing or missing.pop(source) != additions.get(key):
            return False
    return not missing


@dataclass(frozen=True)
class _ResolvedPair:
    series: MetadataSnapshot
    issue: MetadataSnapshot
    primary: ExternalIdentityRef | None
    rendered: RenderedArchiveMetadata | None
    conflicts: list[FileMetadataConflict]
    editor_fields: list[IssueMetadataEditorField]
    effective: IssueMetadataEditorReview | None
    choices: FileMetadataChoices
    shared_choices: SharedXmlChoices
    corrections: frozenset[str]
    removal: PublisherIdRemoval | None
    normalize_format: tuple[str, str] | None
    preserve_genre_variants: bool
    metron_root: ET.Element


def resolve_import_pair(
    state: SeriesRefreshState,
    files: ArchiveMetadataFiles,
    *,
    binding: ArchiveMetadataBinding | None = None,
    issue_candidates: tuple[ProviderIssueRead, ...] = (),
) -> tuple[_ResolvedPair, InitialProjection]:
    """Resolve the first paired write without assuming any file fields are managed."""
    from pullbox.services.acquisition_projection import initial_projection

    projection = initial_projection(state, *preserved_roots(files))
    member = state.issues[0]
    archive = reconcile_archive_metadata(
        files, story_baseline=member.baseline, import_credits=member.values.credits
    )
    resolved = resolve_metadata_pair(
        state,
        archive,
        {},
        binding=binding,
        issue_candidates=issue_candidates,
        automatic_pair=True,
        genre_projection=projection.genre_projection,
        arc_projection=projection.arc_projection,
    )
    if resolved.rendered is None or any(c.selected is None for c in resolved.conflicts):
        raise ArchiveMetadataRenderError("library_value_conflict")
    return resolved, projection


def resolve_metadata_pair(
    state: SeriesRefreshState,
    archive: ArchiveMetadataReconciliation,
    choices: FileMetadataChoices,
    editor: IssueMetadataEditorReview | None = None,
    *,
    binding: ArchiveMetadataBinding | None = None,
    issue_candidates: tuple[ProviderIssueRead, ...] = (),
    converts: bool = False,
    previous_count: int | None = None,
    automatic_pair: bool = False,
    paired_date: bool = False,
    edition_source: FileMetadataSource | None = None,
    genre_projection: GenreProjection | None = None,
    arc_projection: ArcProjection | None = None,
    repairs: frozenset[str] = frozenset(),
    file_credits: tuple[MetadataCredit, ...] = (),
    publisher_change: PublisherIdRemoval | None = None,
    publication: PublicationRead | None = None,
) -> _ResolvedPair:
    """Reconcile a verified input, without requiring an already-registered file."""
    file_state = binding.file_metadata if binding else state
    files = archive.files
    managed = editor if isinstance(editor, ManagedIssueReview) else None
    if managed and managed.series_choices:
        if choices:
            raise ArchiveMetadataRenderError("invalid_choice")
        choices = {key: source for key, source in managed.series_choices.items()}
    if previous_count is not None:
        choices = {**choices, "series.issue_count": "library"}
    removal = None
    if publisher_change and managed and managed.file_revision:
        source = managed.series_choices.get("series.publisher")
        if source == "library" or (
            source == "ComicInfo.xml"
            and archive.comicinfo.series.publisher == publisher_change.publisher
        ):
            removal = publisher_change
    formats = (archive.comicinfo.series.series_type, archive.metroninfo.series.series_type)
    managed_sync = not converts and (automatic_pair or bool(managed and managed.library_revision))
    normalize_format = None
    if "series.series_type" not in choices and (managed_sync or formats[0] == "Series"):
        normalize_format = equivalent_format_change(file_state, *formats)
    # Agreed file-only edition labels never reclassify the shared library series.
    keep_format = (
        managed_sync
        and "series.series_type" not in choices
        and preserve_edition_format(file_state, *formats)
    )
    correct_binding = "series.series_type" in repairs
    if normalize_format or correct_binding:
        choices = {**choices, "series.series_type": "library"}
    elif edition_source:
        choices = {**choices, "series.series_type": edition_source}
        if edition_source == "ComicInfo.xml" and formats[0] == "Limited Series":
            normalize_format = ("Single Issue", "Limited Series")
        elif edition_source == "ComicInfo.xml" and formats[0]:
            raw = formats[0]
            if label := archive_format_label(COMICINFO_FORMAT_ALIASES.get(raw, raw)):
                normalize_format = (raw, label)
        elif formats[0] and (label := archive_format_label(formats[1])):
            normalize_format = (formats[0], label)
    elif keep_format:
        choices = {**choices, "series.series_type": "ComicInfo.xml"}
    roots = preserved_roots(files, allow_price_review=editor is not None)
    if managed_sync and files.verified_collection:
        from pullbox.services.collection_titles import with_collection_title

        archive = with_collection_title(archive, state.issues[0], roots[1])
    if binding:
        series, issue = assemble_bound_archive_metadata(
            binding, archive, now=datetime.now(UTC), issue_candidates=issue_candidates
        )
        primary = archive_primary_identity(binding, archive)
    else:
        series, issue = assemble_archive_metadata_state(state, archive, now=datetime.now(UTC))
        primary = select_archive_primary_identity(state, archive)
        if verified_publisher_alias(state, archive, series, issue, state.publisher_names):
            repairs = repairs | {"series.publisher"}
        if not archive.metroninfo.issue.credits and comicinfo_credit_additions(
            state, archive, issue
        ):
            repairs = repairs | {"issue.credits"}
    corrections: frozenset[str] = frozenset()
    verified_summary = False
    if not converts:
        corrections = verified_comicinfo_corrections(state, archive, series, issue) | repairs
        if paired_date:
            corrections = corrections | {"issue.cover_date"}
        corrections = corrections.difference(choices)
        if editor and {"store_date", "cover_date"}.intersection(editor.edits):
            corrections = corrections.difference({"issue.cover_date"})
        if automatic_pair or (managed and managed.library_revision):
            projected = file_series_values(series, issue, archive)
            if (
                projected.values.publisher != series.values.publisher
                and "series.publisher" not in choices
            ):
                corrections = corrections | {"series.publisher"}
            from pullbox.services.managed_appearance_sync import provider_managed

            member = state.issues[0]
            ci_text = archive.comicinfo.issue.description
            mi_text = archive.metroninfo.issue.description
            description = issue.values.description
            verified_summary = (
                member.baseline is not None
                and description is not None
                and description == member.values.description
                and not any(o.field == "description" and o.user_override for o in issue.origins)
                and any(text and text != description for text in (ci_text, mi_text))
                and "issue.description" not in choices
                and not (editor and "description" in editor.edits)
                and not isinstance(editor, RefreshedIssueReview)
                and provider_managed(member.baseline, member, "description")
                and (
                    identified_comicinfo(state, archive, issue)
                    or (
                        identified_paired_summary(state, archive, issue)
                        and restores_summary(description, ci_text, mi_text, from_library=True)
                    )
                )
            )
            if automatic_pair:
                series = projected
                summary = reconcile_summary(
                    member, issue, ci_text, mi_text, verified=verified_summary
                )
                if summary is not None:
                    issue = summary
                    corrections = corrections | {"issue.description"}
            metron = archive.metroninfo.metron
            if verified_summary and restores_library_summary(
                member,
                ci_text,
                mi_text,
                metron.alternative_number if metron else None,
                editor.edits.get("alternative_number") if editor else None,
            ):
                corrections = corrections | {"issue.description"}
    suggest = bool(
        managed
        and managed.library_revision
        and not managed.edits
        and not isinstance(managed, RefreshedIssueReview)
    )
    preserve_genre_variants = not converts and (
        automatic_pair
        or bool(managed and managed.library_revision and "genres" not in managed.edits)
    )
    fill_gaps = not converts and (suggest or (automatic_pair and editor is None))
    sync_conflicts = set()
    if managed_sync:
        saved_issue = state.issues[0]
        prices = saved_issue.values.prices
        if prices and issue.values.prices == prices and not (editor and "prices" in editor.edits):
            price_state = price_sync_state(roots[1], prices)
            if price_state == "fill":
                corrections = corrections | {"issue.prices"}
            elif price_state == "conflict":
                sync_conflicts.add("prices")
        if (
            not (editor and {"age_rating", "content_rating"}.intersection(editor.edits))
            and RATING_REPAIRS.isdisjoint(repairs)
            and saved_issue.values.content_rating == issue.values.content_rating
            and saved_issue.values.content_rating
        ):
            rating_state = rating_sync_state(*roots, issue)
            if rating_state == "fill":
                corrections = corrections | {"issue.content_rating"}
            elif rating_state == "conflict":
                sync_conflicts.add("age_rating")
            elif (
                automatic_pair
                and binding is not None
                and not saved_issue.values.content_rating.file_rating
                and not roots[0].findtext("AgeRating")
                and (threshold := roots[1].findtext("AgeRating"))
                and not paired_rating(None, threshold, issue.values.age_rating)
            ):
                # A publisher label cannot approve a Metron-only threshold.
                sync_conflicts.add("age_rating")
        lists = managed_list_sync_states(*roots, saved_issue.values, saved_issue.baseline)
        for name, status in lists.items():
            if editor and name in editor.edits:
                continue
            if f"issue.{name}" in repairs:
                if getattr(saved_issue.values, name) != getattr(issue.values, name):
                    raise ArchiveMetadataRenderError("approval_changed")
                continue
            if status == "conflict":
                sync_conflicts.add(name)
            elif getattr(saved_issue.values, name) == getattr(issue.values, name):
                corrections = corrections | {f"issue.{name}"}
    repeated: dict[str, tuple[str, ...]] = {}
    if fill_gaps:
        for tag in ("Characters", "Locations"):
            names = repeated_labels(*roots, state.issues[0], issue, tag)
            if names is None:
                continue
            if automatic_pair and tag == "Characters" and names:
                issue = fill_characters(issue, names)
                corrections = corrections | {"issue.characters"}
            else:
                repeated[tag] = names
    series, issue, editor_fields, conflicts, shared_choices, rendered, effective = (
        review_metadata_pair(
            file_state,
            files,
            archive,
            series,
            issue,
            primary,
            choices,
            editor,
            managed_editor=True,
            allow_cleanup=bool(
                binding
                and managed_sync
                and binding.file_path.casefold().endswith(".cbz")
                and not isinstance(editor, RefreshedIssueReview)
                and not (editor and "description" in editor.edits)
            ),
            verified_summary=verified_summary,
            verified_file_format=edition_source is not None,
            publication=publication,
            preserve_genre_variants=preserve_genre_variants,
            genre_projection=genre_projection,
            arc_projection=arc_projection,
            publisher_id_removal=removal,
            corrections=corrections,
            file_credits=file_credits,
            fill_rating=fill_gaps,
            sync_conflicts=frozenset(sync_conflicts),
            roots=roots,
        )
    )
    for tag, names in repeated.items():
        row = next((c for c in conflicts if c.key == f"xml.{tag}"), None)
        if row and suggest and names:
            suggest_distinct_labels(
                state.issues[0].local_id,
                editor_fields,
                row,
                roots[0].findtext(tag) or "",
                names,
            )
        elif not row and automatic_pair:
            # Mirroring a single document must not silently publish ambiguous names.
            rendered = None
            conflicts.append(
                FileMetadataConflict(
                    key="xml.Characters" if tag == "Characters" else "xml.Locations",
                    label=tag,
                    options=[],
                )
            )
    if previous_count is not None:
        conflicts = [row for row in conflicts if row.key != "series.issue_count"]
    if normalize_format or keep_format or correct_binding:
        conflicts = [row for row in conflicts if row.key != "series.series_type"]
    if suggest:
        member = state.issues[0]
        recovered = (
            issue.values.content_rating if RATING_REPAIRS.intersection(corrections) else None
        )
        content_rating_choices(member, editor_fields, conflicts, recovered)
        suggest_sync_choices(
            conflicts,
            editor_fields,
            member.overrides,
            verified_summary=verified_summary,
        )
    if fill_gaps:
        for row in conflicts:
            if row.key == "xml.AgeRating" and not row.selected and not row.fill_source:
                row.label = "Content rating"
                row.note = (
                    rating_review_note(
                        state,
                        archive,
                        roots[0].findtext("AgeRating"),
                        roots[1].findtext("AgeRating"),
                    )
                    or row.note
                )
    return _ResolvedPair(
        series,
        issue,
        primary,
        rendered,
        conflicts,
        editor_fields,
        effective,
        choices,
        shared_choices,
        corrections,
        removal,
        normalize_format,
        preserve_genre_variants,
        roots[1],
    )


def _prepare(
    target: ArchiveMetadataTarget,
    archive: ArchiveMetadataReconciliation,
    choices: FileMetadataChoices,
    editor: IssueMetadataEditorReview | None = None,
    *,
    previous_count: int | None = None,
    automatic_pair: bool = False,
    paired_date: bool = False,
    edition_source: FileMetadataSource | None = None,
    genre_projection: GenreProjection | None = None,
    arc_projection: ArcProjection | None = None,
    repairs: frozenset[str] = frozenset(),
    file_credits: tuple[MetadataCredit, ...] = (),
    publisher_change: PublisherIdRemoval | None = None,
    publication: PublicationRead | None = None,
) -> PreparedFileMetadata:
    binding = target.binding
    files = archive.files
    managed = editor if isinstance(editor, ManagedIssueReview) else None
    converts = target.path.suffix.casefold() in {".cbr", ".cb7", ".pdf"}
    pair = resolve_metadata_pair(
        binding.metadata,
        archive,
        choices,
        editor,
        binding=binding,
        converts=converts and not automatic_pair,
        previous_count=previous_count,
        automatic_pair=automatic_pair,
        paired_date=paired_date,
        edition_source=edition_source,
        genre_projection=genre_projection,
        arc_projection=arc_projection,
        repairs=repairs,
        file_credits=file_credits,
        publisher_change=publisher_change,
        publication=publication,
    )
    series, issue, primary = pair.series, pair.issue, pair.primary
    rendered, conflicts = pair.rendered, pair.conflicts
    optional = next((c for c in conflicts if c.summary_cleanup), None)
    preserved_summaries = None
    if optional:
        conflicts = [c for c in conflicts if c is not optional]
        ci, mi = preserved_roots(files, allow_price_review=editor is not None)
        preserved_summaries = (ci.findtext("Summary"), mi.findtext("Summary"))
    editor_fields, effective = pair.editor_fields, pair.effective
    choices, shared_choices = pair.choices, pair.shared_choices
    corrections, removal = pair.corrections, pair.removal
    normalize_format, preserve_genre_variants = pair.normalize_format, pair.preserve_genre_variants
    credit_removals = []
    if (
        managed
        and managed.library_revision
        and ("credits" in managed.edits or any(c.key == "issue.credits" for c in conflicts))
    ):
        credit_removals = review_credit_losses(
            binding.metadata.issues[0], archive, issue, conflicts
        )
    if managed and managed.library_revision:
        from pullbox.services.publisher_id_review import describe_publisher_choices

        describe_publisher_choices(
            conflicts, archive, publisher_change, binding.metadata.publisher_names
        )
    evidence = TypeAdapter(ArchiveMetadataTarget).dump_json(target)
    # Compare the same input at open and save, independently of the edited output.
    revision = None
    if editor and editor.library_revision:
        revision = hashlib.sha256(
            evidence
            + hashlib.sha256(files.comicinfo.payload or b"").digest()
            + hashlib.sha256(files.metroninfo.payload or b"").digest()
        ).hexdigest()
    if managed and managed.file_revision and revision != managed.file_revision:
        raise ArchivePublicationError("approval_changed")
    evidence += json.dumps(choices, sort_keys=True, separators=(",", ":")).encode()
    if editor is not None:
        # Confirmation authorizes the already-bound output; it cannot change that output.
        evidence += json.dumps(
            editor.model_dump(exclude={"confirmed_rating", "confirmed_publisher_id"}),
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    if rendered is None:
        return PreparedFileMetadata(
            target,
            series,
            issue,
            primary,
            FileMetadataPreview(
                file_id=binding.library_file_id,
                file_page_count=files.file_page_count,
                file_name=target.path.name,
                changes=[],
                review_key=hashlib.sha256(
                    evidence + (files.comicinfo.payload or b"") + (files.metroninfo.payload or b"")
                ).hexdigest(),
                unchanged=False,
                ready=False,
                editor_file_revision=revision,
                credit_removals=credit_removals,
                editor_direct_save=False if revision else None,
                optional_summary=optional,
                conflicts=conflicts,
                converts_to_cbz=converts,
                editor_fields=editor_fields,
                editor_changed=bool(effective and effective.edits),
            ),
            shared_choices=shared_choices,
            comicinfo_corrections=corrections,
            effective_editor=effective,
        )
    from pullbox.services.metadata_gap_sync import (
        embedded_gap_keys,
        library_gap_fields,
        unclaimed_field,
    )

    changes, equivalent_alias_changes, outputs = _xml_changes(files, rendered)
    ci_values, mi_values = outputs["ComicInfo.xml"], outputs["MetronInfo.xml"]
    scalar_results = {}
    if managed and effective:
        if "description" in effective.edits:
            scalar_results["issue.description"] = FileScalarResult(
                library=issue.values.description,
                comicinfo=ci_values.get("ComicInfo/Summary[1]"),
                metroninfo=mi_values.get("MetronInfo/Summary[1]"),
            )
        if "cover_date" in effective.edits:
            parts = [ci_values.get(f"ComicInfo/{key}[1]") for key in ("Year", "Month", "Day")]
            scalar_results["issue.cover_date"] = FileScalarResult(
                library=issue.values.cover_date.isoformat() if issue.values.cover_date else None,
                comicinfo="-".join(p.zfill(2) if p else "?" for p in parts) if any(parts) else None,
                metroninfo=mi_values.get("MetronInfo/CoverDate[1]"),
            )
        if "series.publisher" in managed.series_choices:
            scalar_results["series.publisher"] = FileScalarResult(
                library=binding.metadata.series.values.publisher,
                comicinfo=ci_values.get("ComicInfo/Publisher[1]"),
                metroninfo=mi_values.get("MetronInfo/Publisher[1]/Name[1]"),
            )
    rating_result = None
    if managed and effective and "content_rating" in effective.edits:
        rating_result = FileRatingResult(
            comicinfo=ci_values.get("ComicInfo/AgeRating[1]"),
            metroninfo=mi_values.get("MetronInfo/AgeRating[1]"),
            protected=any(o.field == "content_rating" and o.user_override for o in issue.origins),
        )
    verified_urls = verified_reference_fields(files, issue, rendered)
    verified_stories: frozenset[str] = frozenset()
    saved_titles = binding.metadata.issues[0].values.story_titles
    if (
        automatic_pair
        and "issue.story_titles" in corrections
        and saved_titles
        and issue.values.story_titles == saved_titles
    ):
        verified_stories = _verified_story_fill(pair.metron_root, rendered, saved_titles)
    other_changes = [
        c
        for c in changes
        if c.field not in verified_urls
        and c.field not in verified_stories
        and not measured_page_change(c, files.file_page_count)
    ]
    saved_issue = binding.metadata.issues[0]
    id_changes = [c for c in other_changes if c.field.startswith("MetronInfo/IDS[")]
    verified_ids: frozenset[str] = frozenset()
    if automatic_pair and _only_verified_id_additions(
        pair.metron_root, saved_issue.identities, id_changes
    ):
        verified_ids = frozenset(c.field for c in id_changes)
    gap_fields: frozenset[str] = frozenset()
    incoming: frozenset[str] = frozenset()
    if (
        automatic_pair
        and not converts
        and not conflicts
        and len(changes) < 200
        and files.comicinfo.payload
        and files.metroninfo.payload
    ):
        incoming = embedded_gap_keys(binding.metadata, archive, issue, file_credits)
        gap_fields = library_gap_fields(
            binding.metadata, archive, series, issue, changes, outputs, incoming
        )
        if incoming:
            gap_fields |= _verified_list_spacing(
                binding.metadata, archive, issue, changes, mi_values, paired=True
            )
    replacing_protected_rating = (
        effective
        and "age_rating" in effective.edits
        and saved_issue.file_rating_protected
        and saved_issue.values.age_rating != issue.values.age_rating
    )
    confirm_adult = bool(
        effective
        and "age_rating" in effective.edits
        and "content_rating" in effective.edits
        and issue.values.age_rating is SharedAgeRating.ADULTS_ONLY
        and (
            binding.metadata.issues[0].values.content_rating != issue.values.content_rating
            or any("AgeRating" in c.field for c in changes)
        )
    )
    removed_rating = bool(
        effective
        and "content_rating" in effective.edits
        and "age_rating" in effective.edits
        and any(
            c.field in {"ComicInfo/AgeRating[1]", "MetronInfo/AgeRating[1]"}
            and c.before
            and c.after is None
            for c in changes
        )
    )
    review_key = hashlib.sha256(evidence + rendered.comicinfo + rendered.metroninfo).hexdigest()
    canonical_names = False
    if not converts:
        with ZipFile(target.path) as archive_file:
            canonical_names = {"ComicInfo.xml", "MetronInfo.xml"} <= set(archive_file.namelist())
    unchanged = (
        canonical_names
        and not (managed and managed.comicinfo_merge)
        and files.comicinfo.payload == rendered.comicinfo
        and files.metroninfo.payload == rendered.metroninfo
        and not (effective and any(edit.source != "reset" for edit in effective.edits.values()))
    )
    if (
        not converts
        and not choices
        and not (managed and managed.comicinfo_merge)
        and effective
        and effective.edits
        and all(e.source == "reset" for e in effective.edits.values())
        and {f"issue.{key}" for key in effective.edits}
        <= {f.key for f in editor_fields if f.reset_only}
    ):
        # A release-only field cannot authorize even incidental archive normalization.
        changes, unchanged = [], True
        review_key = hashlib.sha256(
            evidence + (files.comicinfo.payload or b"") + (files.metroninfo.payload or b"")
        ).hexdigest()
    return PreparedFileMetadata(
        target,
        series,
        issue,
        primary,
        FileMetadataPreview(
            file_id=binding.library_file_id,
            file_page_count=files.file_page_count,
            file_name=target.path.name,
            changes=changes[:200],
            editor_file_revision=revision,
            credit_removals=credit_removals,
            rating_result=rating_result,
            scalar_results=scalar_results,
            optional_summary=optional,
            rating_confirmation=(
                "Adults Only"
                if confirm_adult
                else "Clear ratings"
                if removed_rating and not issue.values.age_rating
                else "Remove ComicInfo rating"
                if removed_rating
                else None
            ),
            publisher_id_removal=removal,
            editor_direct_save=(
                canonical_names
                and not (managed and managed.comicinfo_merge)
                and not confirm_adult
                and not removed_rating
                and not replacing_protected_rating
                and not credit_removals
                and not removal
                and not conflicts
                and not choices
                and _only_requested_changes(
                    effective,
                    editor_fields,
                    other_changes,
                    verified_collection=files.verified_collection,
                )
                if revision and effective
                else None
            ),
            review_key=review_key,
            unchanged=unchanged,
            converts_to_cbz=converts,
            conflicts=conflicts,
            editor_fields=editor_fields,
            editor_changed=bool(
                (effective and effective.edits) or (managed and managed.sync_file and not unchanged)
            ),
        ),
        shared_choices=shared_choices,
        effective_editor=effective,
        equivalent_format_change=normalize_format,
        verified_paired_date=paired_date,
        preserved_summaries=preserved_summaries,
        preserve_genre_variants=preserve_genre_variants,
        comicinfo_corrections=corrections,
        equivalent_alias_changes=equivalent_alias_changes,
        verified_reference_fields=verified_urls,
        verified_id_fields=verified_ids,
        verified_gap_fields=gap_fields,
        check_embedded_gaps=bool(
            editor
            and not changes
            and files.comicinfo.payload
            and files.metroninfo.payload
            and any(
                unclaimed_field(saved_issue, key) and getattr(archive.issue, key)
                for key in ("prices", "description", "credits")
            )
        ),
        embedded_fills=incoming,
        verified_story_fields=verified_stories,
        verified_spacing_fields=(
            _verified_list_spacing(binding.metadata, archive, issue, changes, mi_values)
            if automatic_pair and not converts
            else frozenset()
        ),
    )


async def recover_file_metadata(
    factory: async_sessionmaker[AsyncSession], operation: UUID
) -> PublicationState | None:
    """Classify one owned receipt; never publish or remove files during recovery."""
    async with factory() as session:
        receipt = await load_archive_publication(session, operation)
    if receipt is None:
        return None
    if receipt.plan.import_owner is not None:
        raise ArchivePublicationError("publication_review")
    if receipt.state in {PublicationState.FINALIZED, PublicationState.ABANDONED}:
        return receipt.state
    inspection = await inspect_archive_publication(receipt)
    async with factory.begin() as session:
        receipt = await reconcile_archive_publication(session, receipt, inspection)
    if receipt.state is PublicationState.PUBLISHED:
        inspection = await inspect_archive_publication(receipt)
        async with factory.begin() as session:
            receipt = await finalize_archive_publication(session, receipt, inspection)
    if receipt.state is PublicationState.REVIEW:
        raise ArchivePublicationError("publication_review")
    return receipt.state


async def write_file_metadata(
    factory: async_sessionmaker[AsyncSession],
    issue_id: int,
    review_key: str,
    operation: UUID,
    *,
    limit: int,
    check_control: ControlCheck,
    progress: ProgressCallback,
    job_id: str | None = None,
    choices: FileMetadataChoices | None = None,
    editor: IssueMetadataEditorReview | None = None,
    propagation_fields: frozenset[str] | None = None,
    automatic_pair: bool = False,
    acquisition: bool = False,
    series_sync: bool = False,
    remember_size_limit: int | None = None,
    include_rescan: bool = False,
    projection_digest: str | None = None,
) -> str:
    """Approval is checked again before staging and under the publication lock."""
    from uuid import uuid5

    from pullbox.services.metadata_sync_exemption import checked_sync_limit, require_exemption
    from pullbox.services.native_file_metadata import write_native_file_metadata

    if projection_digest is not None and (
        not automatic_pair
        or not job_id
        or editor
        or propagation_fields
        or series_sync
        or remember_size_limit is not None
        or include_rescan
    ):
        raise ArchivePublicationError("approval_changed")
    if acquisition and (editor or propagation_fields or automatic_pair or series_sync or job_id):
        raise ArchivePublicationError("approval_changed")
    async with factory() as reader:
        native_conversion = await reader.scalar(
            select(LibraryConversion.id).where(
                LibraryConversion.operation_id == str(uuid5(operation, "native-metadata"))
            )
        )
        file = await reader.scalar(select(LibraryFile).where(LibraryFile.issue_id == issue_id))
        native = file is not None and file.file_path.casefold().endswith((".cbr", ".cb7", ".pdf"))
    if native or native_conversion is not None:
        if (
            editor is not None
            or propagation_fields is not None
            or automatic_pair
            or (acquisition and choices is not None)
        ):
            raise ArchiveMetadataBindingError("editor_conversion_required")
        return await write_native_file_metadata(
            factory,
            issue_id,
            review_key,
            operation,
            choices=choices,
            check_control=check_control,
            progress=progress,
            limit=limit,
            acquisition=acquisition,
        )
    recovered = await recover_file_metadata(factory, operation)
    if recovered is PublicationState.FINALIZED:
        return "recovered"
    if recovered is not None:
        raise ArchivePublicationError("approval_changed")
    await check_control()
    async with factory() as session:
        if acquisition:
            prepared = await prepare_acquired_metadata(
                session, issue_id, limit=limit, choices=choices
            )
        else:
            prepared = await prepare_file_metadata(
                session,
                issue_id,
                choices=choices,
                editor=editor,
                propagation_fields=propagation_fields,
                check_catalog_count=automatic_pair,
                automatic_pair=automatic_pair,
            )
        if projection_digest is not None:
            from pullbox.services.library_sync import projection_review

            if any(v != "library" for v in (choices or {}).values()) or projection_review(
                prepared, tuple(choices or {})
            ):
                raise ArchivePublicationError("approval_changed")
        elif automatic_pair:
            from pullbox.services.metadata_sync import enabled, pair_review_reason

            if (
                editor
                or choices
                or propagation_fields
                or not await enabled(session)
                or pair_review_reason(prepared)
            ):
                raise ArchivePublicationError("approval_changed")
    if not prepared.preview.ready:
        raise ArchivePublicationError("unresolved_conflicts")
    if prepared.preview.review_key != review_key:
        raise ArchivePublicationError("approval_changed")
    if prepared.preview.rating_confirmation != (editor.confirmed_rating if editor else None):
        raise ArchivePublicationError("approval_changed")
    removal = prepared.preview.publisher_id_removal
    confirmed = editor.confirmed_publisher_id if isinstance(editor, ManagedIssueReview) else None
    if (removal.id if removal else None) != confirmed:
        raise ArchivePublicationError("approval_changed")
    syncing = (
        series_sync
        or automatic_pair
        or (isinstance(editor, ManagedIssueReview) and editor.sync_file)
    )
    editor = prepared.effective_editor
    if automatic_pair and prepared.library_only:
        from pullbox.services.verified_issue_sync import save_verified_fields

        await check_control()
        async with factory.begin() as session:
            await save_verified_fields(
                session,
                prepared.target,
                prepared.issue,
                prepared.embedded_fills,
                prepared.gap_digest,
            )
        return "unchanged"
    if prepared.preview.unchanged:
        if editor and editor.edits:
            from pullbox.services.issue_metadata_override_release import release_issue_overrides

            await check_control()
            async with factory.begin() as session:
                return await release_issue_overrides(session, prepared, editor, operation, job_id)
        return "unchanged"
    target, series, issue = prepared.target, prepared.series, prepared.issue
    if propagation_fields and prepared.managed_replacements:
        from pullbox.services.series_metadata_propagation_rendering import REPLACEMENTS

        propagation_fields = propagation_fields.union(
            REPLACEMENTS[key] for key in prepared.managed_replacements
        )
    identity_only = isinstance(editor, ManagedIssueReview) and editor.identity_write
    exemption_limit = remember_size_limit
    if remember_size_limit is not None:
        if not series_sync or not job_id or limit <= remember_size_limit:
            raise ArchivePublicationError("approval_changed")
    elif syncing and file is not None and file.id == target.binding.library_file_id:
        budget = await checked_sync_limit(file, target, review_key, limit)
        if budget is not None:
            exemption_limit, limit = limit, budget
            await check_control()
    limit = max(limit, prepared.approved_resource_limit or 0)
    try:
        async with stage_cbz_metadata_interruptible(
            target.path,
            target.path.parent,
            _for_render(series, prepared.comicinfo_corrections),
            _for_render(issue, prepared.comicinfo_corrections, editor),
            max_uncompressed_bytes=limit,
            primary_identity=prepared.primary,
            previous_series=target.binding.metadata.series.baseline,
            previous_issue=target.binding.metadata.issues[0].baseline,
            cancellation_check=check_control,
            progress_callback=progress,
            shared_choices=prepared.shared_choices,
            preserve_genre_variants=prepared.preserve_genre_variants,
            preserved_summaries=prepared.preserved_summaries,
            preserve_hidden_fields=isinstance(editor, ManagedIssueReview),
            genre_projection=prepared.genre_projection,
            arc_projection=prepared.arc_projection,
            reviewed_xml_fields=repair_fields(prepared.comicinfo_corrections)
            | (editor.reviewed_xml_fields if editor else frozenset()),
            legacy_artist_projection=prepared.legacy_artist_projection,
            verified_series_title=prepared.verified_series_title,
            verified_collection=target.binding.verified_collection,
            publisher_id_removal=removal,
            comicinfo_merge=editor.comicinfo_merge
            if isinstance(editor, ManagedIssueReview)
            else None,
            expected_file_pages=prepared.preview.file_page_count,
            propagation_fields=propagation_fields,
            identity_only=identity_only,
        ) as staged:
            plan = await prepare_archive_publication(
                target,
                staged,
                series,
                issue,
                preserve_genre_variants=prepared.preserve_genre_variants,
                preserved_summaries=prepared.preserved_summaries,
                preserve_hidden_fields=isinstance(editor, ManagedIssueReview),
                genre_projection=prepared.genre_projection,
                arc_projection=prepared.arc_projection,
                propagation_fields=propagation_fields,
                previous_catalog_count=prepared.previous_catalog_count,
                legacy_artist_projection=prepared.legacy_artist_projection,
                identity_only=identity_only,
            )
            if projection_digest is not None and projection_digest != plan.source_digest:
                raise ArchivePublicationError("approval_changed")
            if prepared.gap_digest and plan.source_digest != prepared.gap_digest:
                raise ArchivePublicationError("approval_changed")
            if prepared.registered_count_digest:
                if plan.source_digest != prepared.registered_count_digest:
                    raise ArchivePublicationError("approval_changed")
                plan = plan.model_copy(update={"registered_count": True})
            if prepared.binding_proof:
                plan = plan.model_copy(update={"binding_proof": prepared.binding_proof})
            if prepared.title_from_import:
                plan = plan.model_copy(
                    update={"legacy_series_title": prepared.verified_series_title}
                )
            if projection_digest is not None:
                plan = plan.model_copy(update={"projection_only": True})
            elif (
                acquisition
                or automatic_pair
                or (isinstance(editor, ManagedIssueReview) and editor.library_revision)
            ):
                # Persist the scope before publishing so restart recovery honors the same decision.
                plan = plan.model_copy(
                    update={
                        "issue_only": True,
                        "issue_roster_updates": prepared.managed_replacements,
                        "subject_assignments": editor.subject_assignments if editor else {},
                        "character_assignments": (
                            editor.edits["characters"].cast
                            if editor and "characters" in editor.edits
                            else None
                        ),
                        "creator_assignments": (
                            editor.edits["credits"].billing
                            if editor and "credits" in editor.edits
                            else None
                        ),
                    }
                )
            if job_id is not None:
                plan = plan.model_copy(
                    update={
                        "metadata_job_id": job_id,
                        "remember_sync_size_limit": remember_size_limit,
                        "include_rescan": include_rescan,
                    }
                )
            await check_control()
            async with factory.begin() as session:
                await lock_file_mutation_admission(session)
                await ensure_no_active_import_file_mutation(session)
                await _require_no_import_owner(session, target.binding.library_file_id)
                if exemption_limit is not None:
                    await require_exemption(session, plan, exemption_limit)
                await record_archive_publication(session, plan, operation)
            await check_control()
            async with factory.begin() as session:
                receipt = await publish_archive_publication(session, operation)
            # Once the replacement is committed, finish accounting even if cancel arrives.
            inspection = await inspect_archive_publication(receipt)
            async with factory.begin() as session:
                await finalize_archive_publication(session, receipt, inspection)
        return "written"
    except BaseException:
        # The owned intent is settled before cancellation releases the job lane.
        task = asyncio.create_task(recover_file_metadata(factory, operation))
        if await drain_task(task) is PublicationState.FINALIZED:
            return "recovered"
        raise
