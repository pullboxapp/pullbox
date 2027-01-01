"""Opt-in synchronization of managed files after an interactive library change."""

import re
from dataclasses import dataclass
from typing import Literal, get_args
from uuid import uuid4

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.archive_metadata_fields import (
    archive_format_label,
    archive_issue_title,
    archive_language_code,
    cover_import_credits,
    distinct_penciller_billing,
)
from pullbox.core.log_sanitizer import sanitize_log_string
from pullbox.models import Issue, LibraryFile
from pullbox.models.config import SystemConfig
from pullbox.models.library import FileFormat, LibraryFileStorageMode
from pullbox.schemas.issue_file_metadata import FileMetadataChange
from pullbox.schemas.issue_metadata_editor import (
    LIBRARY_ISSUE_FIELDS,
    ManagedIssueReview,
    RefreshedIssueReview,
)
from pullbox.schemas.metadata_labels import MANAGED_LIST_FIELDS
from pullbox.schemas.metadata_snapshot import MetadataValues, SharedAgeRating
from pullbox.schemas.series_metadata_propagation import (
    PropagationField,
    PropagationPlan,
    PropagationTarget,
)
from pullbox.services.catalog_count_sync import COUNT_PATHS
from pullbox.services.issue_file_metadata import (
    PreparedFileMetadata,
    measured_page_change,
    prepare_file_metadata,
    xml_changes_match,
    xml_issue_field,
)
from pullbox.services.issue_file_metadata_review import PUBLISHER_PATHS
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.services.issue_metadata_editor import issue_library_revision
from pullbox.services.metadata_series_refresh_state import (
    RefreshEntityState,
    read_series_refresh_state,
)
from pullbox.services.registered_binding import FORMAT_PATHS
from pullbox.services.series_metadata_propagation import KEY, series_key
from pullbox.services.series_title_sync import TITLE_PATHS
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobType


async def enabled(session: AsyncSession, key: str = "metadata_sync_comics") -> bool:
    value = await session.scalar(select(SystemConfig.value).where(SystemConfig.key == key))
    return bool(value and value.lower() in ("true", "1"))


def managed_files(series_id: int) -> Select[int, str | None, int]:
    return (
        select(Issue.id, Issue.issue_number_text, LibraryFile.id)
        .join(LibraryFile, LibraryFile.issue_id == Issue.id)
        .where(
            Issue.series_id == series_id,
            LibraryFile.storage_mode == LibraryFileStorageMode.MANAGED,
            LibraryFile.file_format == FileFormat.CBZ,
        )
    )


async def sync_settings(
    session: AsyncSession, series_id: int | None = None
) -> dict[str, bool | int]:
    comics = await enabled(session)
    count = 0
    if comics and series_id is not None:
        count = (
            await session.scalar(
                select(func.count()).select_from(managed_files(series_id).subquery())
            )
            or 0
        )
    return {
        "comics": comics,
        "sidecars": await enabled(session, "series_sidecars_on_refresh"),
        "files": count,
    }


async def before_sync(
    session: AsyncSession, series_id: int, *, include_sidecars: bool = False
) -> RefreshEntityState | None:
    if not await enabled(session) and not (
        include_sidecars and await enabled(session, "series_sidecars_on_refresh")
    ):
        return None
    return (await read_series_refresh_state(session, series_id, include_issues=False)).series


def _format(values: MetadataValues) -> str | None:
    raw = values.archive_format or values.series_type
    return archive_format_label(raw) if raw else None


def _expected(values: MetadataValues) -> dict[str, str]:
    # Never replace independently edited XML just because both documents agree.
    language = archive_language_code(values.language) or values.language
    fields = {
        "ComicInfo/Series[1]": values.title,
        "MetronInfo/Series[1]/Name[1]": values.title,
        "ComicInfo/Publisher[1]": values.publisher,
        "MetronInfo/Publisher[1]/Name[1]": values.publisher,
        "ComicInfo/LanguageISO[1]": language,
        "MetronInfo/Series[1]/@lang": language,
        "ComicInfo/Format[1]": _format(values),
        "MetronInfo/Series[1]/Format[1]": _format(values),
        "MetronInfo/Series[1]/SortName[1]": values.sort_title,
        "MetronInfo/Series[1]/StartYear[1]": values.year_start,
        "MetronInfo/Series[1]/Volume[1]": values.volume,
        "MetronInfo/Series[1]/VolumeCount[1]": values.volume_count,
    }
    for index, row in enumerate(values.publication_titles or (), 1):
        prefix = f"MetronInfo/Series[1]/AlternativeNames[1]/AlternativeName[{index}]"
        fields[prefix] = row.name
        fields[prefix + "/@lang"] = row.language
    return {k: str(v) for k, v in fields.items() if v is not None}


async def queue_series_sync(
    session: AsyncSession,
    manager: JobQueueManager,
    username: str,
    before: RefreshEntityState | None,
    after: RefreshEntityState,
    *,
    check_existing: bool = False,
    sync_run_id: str | None = None,
) -> bool:
    if before is None or before.local_id != after.local_id or not await enabled(session):
        return False
    all_fields: frozenset[PropagationField] = frozenset(get_args(PropagationField.__value__))
    fields = frozenset(
        k
        for k in all_fields
        if (
            _format(before.values) != _format(after.values)
            if k == "format"
            else getattr(before.values, k) != getattr(after.values, k)
        )
    )
    if not fields and not check_existing:
        return False
    rows = (
        await session.execute(managed_files(after.local_id).order_by(Issue.id).limit(10001))
    ).all()
    if not rows:
        return False
    if len(rows) > 10000 or len({r[0] for r in rows}) != len(rows):
        raise ValueError(
            "Could not safely identify the managed comic files. Check the series library files."
        )
    previous = _expected(before.values)
    refresh_paths = None
    if check_existing:
        refreshed = _expected(after.values)
        refresh_paths = frozenset(
            key
            for key in previous.keys() | refreshed.keys()
            if previous.get(key) != refreshed.get(key)
        )
    plan = PropagationPlan(
        series_id=after.local_id,
        series_key=await series_key(session, after.local_id),
        mode="sync",
        fields=all_fields if check_existing else fields,
        previous_xml=previous,
        refresh_paths=refresh_paths,
        targets=tuple(
            PropagationTarget(
                issue_id=issue_id,
                file_id=file_id,
                label=f"Issue {number}",
                operation_id=uuid4().hex,
            )
            for issue_id, number, file_id in rows
        ),
    )
    title = sanitize_log_string(" ".join((after.values.title or "Untitled").split())[:160])
    job = await manager.create_job(
        session,
        JobType.FILE_METADATA,
        f"Synchronize series metadata: {title} (series {after.local_id})",
        {KEY: plan.model_dump(mode="json")},
        created_by=username,
    )
    if sync_run_id:
        from pullbox.utilities.logging_config import persist_runtime_utility_log

        # The queue reserves parent_job_id for rollback, not refresh follow-ups.
        for run_id, related, message in (
            (sync_run_id, job.id, f"Queued file synchronization for {len(rows)} files."),
            (job.id, sync_run_id, "File synchronization requested by metadata refresh."),
        ):
            persist_runtime_utility_log(
                session,
                configured_level="INFO",
                job_id=run_id,
                level="INFO",
                message=message,
                extra={
                    "series_id": after.local_id,
                    "run_id": run_id,
                    "related_job_id": related,
                    "phase": "files",
                },
            )
    return True


def safe_language_change(change: FileMetadataChange) -> bool:
    """Only fill a missing code or normalize casing in the reconciled projection."""
    return (
        change.field in {"ComicInfo/LanguageISO[1]", "MetronInfo/Series[1]/@lang"}
        and change.after is not None
        and archive_language_code(change.after) == change.after
        and (change.before is None or archive_language_code(change.before) == change.after)
    )


def proven_count_change(prepared: PreparedFileMetadata, change: FileMetadataChange) -> bool:
    previous = prepared.previous_catalog_count
    current = prepared.target.binding.metadata.series.values.issue_count
    return (
        previous is not None
        and current is not None
        and change.field in COUNT_PATHS
        and (
            change.before == str(previous)
            or (change.field == "MetronInfo/Series[1]/IssueCount[1]" and change.before is None)
        )
        and change.after == str(current)
    )


def _verified_file_projection(prepared: PreparedFileMetadata, change: FileMetadataChange) -> bool:
    if prepared.binding_proof and change.field in FORMAT_PATHS:
        return bool(
            change.after and change.after == _format(prepared.target.binding.metadata.series.values)
        )
    if measured_page_change(change, prepared.preview.file_page_count):
        return True
    return (
        prepared.target.binding.verified_collection
        and change.field in {"ComicInfo/Title[1]", "MetronInfo/CollectionTitle[1]"}
        and change.before is None
        and bool(change.after)
        and change.after == archive_issue_title(prepared.issue.values.title)
    )


def safe_sync_correction(prepared: PreparedFileMetadata, change: FileMetadataChange) -> bool:
    if (
        change.field in prepared.verified_id_fields
        or (prepared.gap_digest is not None and change.field in prepared.verified_gap_fields)
        or change.field in prepared.verified_spacing_fields
    ):
        return True
    if prepared.verified_id_fields:
        # Only previously verified links may accompany a proven, lossless roster update.
        field = xml_issue_field(change)
        if (
            field == "credits" or field in prepared.managed_replacements
        ) and field not in prepared.prior_link_additions:
            return False
        if field == "story_titles":
            return change.field in prepared.verified_story_fields
    if change.field in {"ComicInfo/Number[1]", "MetronInfo/Number[1]"}:
        number = prepared.target.binding.metadata.issues[0].values.issue_number_text
        return bool(
            number
            and change.before
            and change.after
            and change.before.isascii()
            and change.after.isascii()
            and number.isascii()
            and len(change.before) < 500
            and change.before.upper() == change.after.upper() == number.upper()
        )
    if _verified_file_projection(prepared, change):
        return True
    if prepared.arc_projection and xml_changes_match({"story_arcs"}, [change]):
        return True
    if prepared.genre_projection and xml_changes_match({"genres"}, [change]):
        return True
    if prepared.managed_replacements and xml_changes_match(
        set(prepared.managed_replacements), [change]
    ):
        return True
    if change.field in prepared.verified_reference_fields:
        return True
    if change.field in {"ComicInfo/AgeRating[1]", "MetronInfo/AgeRating[1]"}:
        if "issue.age_rating" in prepared.comicinfo_corrections:
            recovered = prepared.issue.values.age_rating
            return (
                change.field == "MetronInfo/AgeRating[1]"
                and change.before == "Unknown"
                and recovered
                in (SharedAgeRating.MATURE, SharedAgeRating.TEEN, SharedAgeRating.EVERYONE)
                and change.after == recovered.labels[1]
            )
        saved_rating = prepared.target.binding.metadata.issues[0].values.content_rating
        if saved_rating and (rating := saved_rating.file_rating):
            expected = rating.labels[0 if change.document == "ComicInfo.xml" else 1]
            return bool(
                rating is not SharedAgeRating.ADULTS_ONLY
                and expected
                and change.before in (None, "Unknown")
                and change.after == expected
            )
    if "issue.credits" in prepared.comicinfo_corrections and xml_changes_match(
        {"credits"}, [change]
    ):
        # Adding a name shifts indexed Metron rows. The verified comparison used
        # complete name/role pairs; unrelated fields (including IDs) still block.
        return change.document == "MetronInfo.xml" or change.after is not None
    if change.field == "ComicInfo/Penciller[1]" and not prepared.legacy_artist_projection:
        bound = prepared.target.binding.metadata.issues[0]
        credits = prepared.issue.values.credits
        if (
            change.document != "ComicInfo.xml"
            or not change.before
            # The preview caps XML text at 500 characters. Never compare a prefix.
            or len(change.before) >= 500
            or not change.after
            or not credits
            or "credits" in bound.overrides
            or any(o.field == "credits" and o.user_override for o in prepared.issue.origins)
            or (bound.values.credits and bound.values.credits != credits)
        ):
            return False
        names = [c.name for c in credits if "penciller" in c.role.split(", ")]
        return distinct_penciller_billing(change.before, names) == change.after
    if change.before is None and change.after is not None:
        saved = prepared.target.binding.metadata.issues[0].values
        if (
            "issue.prices" in prepared.comicinfo_corrections
            and saved.prices
            and saved.prices == prepared.issue.values.prices
            and xml_changes_match({"prices"}, [change])
        ):
            return True
        if any(
            getattr(saved, field)
            and getattr(saved, field) == getattr(prepared.issue.values, field)
            and xml_changes_match({field}, [change])
            for field in MANAGED_LIST_FIELDS
        ):
            return True
    if "issue.characters" in prepared.comicinfo_corrections:
        if change.field == "ComicInfo/Characters[1]":
            return change.before is not None and change.after is not None
        if re.fullmatch(r"MetronInfo/Characters\[1\]/Character\[\d+\]", change.field):
            return change.before is None and change.after is not None
    if "issue.notes" in prepared.comicinfo_corrections and change.field == "ComicInfo/Notes[1]":
        note = prepared.issue.values.notes
        bound = prepared.target.binding.metadata.issues[0]
        if not note or not change.before or not change.after or len(change.after) >= 500:
            return False
        expected = (
            change.before if change.before.startswith(note + " ") else f"{note} {change.before}"
        )
        return change.after in (expected, f"{expected} [cv_issue_id:{bound.comicvine_id}]")
    if "issue.description" in prepared.comicinfo_corrections and change.field in {
        "ComicInfo/Summary[1]",
        "MetronInfo/Summary[1]",
    }:
        # The complete texts were compared before preview truncation, and the
        # renderer verified the chosen Summary in both output documents.
        return change.before is not None and change.after is not None
    if (
        "issue.cover_date" in prepared.comicinfo_corrections
        and change.document == "MetronInfo.xml"
        and change.field == "MetronInfo/CoverDate[1]"
    ):
        dates = prepared.target.binding.metadata.issues[0].values
        return (
            prepared.verified_paired_date
            and dates.cover_date is not None
            and dates.cover_date == prepared.issue.values.cover_date
            and change.before == dates.cover_date.replace(day=1).isoformat()
            and change.after == dates.cover_date.isoformat()
        )
    if change.document == "ComicInfo.xml" and change.field in prepared.equivalent_alias_changes:
        return True
    if (
        change.document == "ComicInfo.xml"
        and change.field == "ComicInfo/Publisher[1]"
        and change.before == "Image"
        and change.after == "Image Comics"
        and prepared.target.binding.metadata.series.values.publisher == "Image"
    ):
        # Only the verified file projection can emit this spelling over library "Image".
        return True
    if "series.publisher" in prepared.comicinfo_corrections and change.field in PUBLISHER_PATHS:
        return change.after == prepared.target.binding.metadata.series.values.publisher
    if change.document == "ComicInfo.xml" and "issue.cover_date" in prepared.comicinfo_corrections:
        values = prepared.target.binding.metadata.issues[0].values
        if values.store_date and values.cover_date:
            for part in ("year", "month", "day"):
                if change.field == f"ComicInfo/{part.title()}[1]":
                    return change.before == str(
                        getattr(values.store_date, part)
                    ) and change.after == str(getattr(values.cover_date, part))
    if prepared.verified_series_title and change.field in TITLE_PATHS:
        return (
            change.before == prepared.verified_series_title
            and change.after == prepared.target.binding.metadata.series.values.title
        )
    if prepared.legacy_artist_projection and change.field == "ComicInfo/Penciller[1]":
        credits = prepared.target.binding.metadata.issues[0].values.credits
        if not credits or credits != prepared.issue.values.credits:
            return False

        def pencils(original: bool) -> str:
            return ", ".join(
                c.name
                for c in cover_import_credits(credits, original=original)
                if "penciller" in c.role.split(", ")
            )

        return change.before == pencils(True) and change.after == pencils(False)
    return (
        safe_language_change(change)
        or proven_count_change(prepared, change)
        or (
            change.field == "ComicInfo/Format[1]"
            and prepared.equivalent_format_change == (change.before, change.after)
        )
        or (
            change.field == "MetronInfo/Series[1]/Format[1]"
            and prepared.equivalent_format_change
            == (change.before, change.after)
            == ("Single Issue", "Limited Series")
        )
    )


@dataclass(frozen=True)
class SyncReview:
    reason: str
    fields: tuple[str, ...] = ()


def _sync_key(change: FileMetadataChange) -> str:
    # Use known keys only. An unrecognized XML tag is not safe diagnostic text.
    if field := xml_issue_field(change):
        return f"issue.{field}"
    if change.field in TITLE_PATHS:
        return "series.title"
    if change.field in PUBLISHER_PATHS:
        return "series.publisher"
    if change.field in COUNT_PATHS:
        return "series.issue_count"
    if change.field in FORMAT_PATHS:
        return "series.series_type"
    if change.field.startswith("MetronInfo/IDS["):
        return "issue.provider_ids"
    if change.field.startswith("MetronInfo/Series[1]/AlternativeNames["):
        return "series.publication_titles"
    return {
        "ComicInfo/LanguageISO[1]": "series.language",
        "MetronInfo/Series[1]/@id": "series.provider_id",
        "MetronInfo/Series[1]/@lang": "series.language",
        "MetronInfo/Series[1]/SortName[1]": "series.sort_title",
        "MetronInfo/Series[1]/StartYear[1]": "series.year_start",
        "ComicInfo/Volume[1]": "series.volume",
        "MetronInfo/Series[1]/Volume[1]": "series.volume",
        "MetronInfo/Series[1]/VolumeCount[1]": "series.volume_count",
        "ComicInfo/Number[1]": "issue.issue_number",
        "MetronInfo/Number[1]": "issue.issue_number",
    }.get(change.field, "xml.metadata")


def _review_label(key: str) -> str:
    return {
        "issue.description": "Summary",
        "issue.credits": "Creator credits",
        "issue.prices": "Cover prices",
        "issue.age_rating": "Content rating",
        "issue.provider_ids": "Issue provider IDs",
        "series.provider_id": "Series provider ID",
        "series.title": "Series title",
        "series.series_type": "Publication format",
        "series.year_start": "Start year",
        "series.volume_count": "Total volumes",
        "series.publication_titles": "Alternate publication titles",
        "xml.metadata": "Other embedded metadata",
    }.get(key, key.partition(".")[2].replace("_", " ").capitalize())


def change_review(changes: list[FileMetadataChange], library: tuple[str, ...] = ()) -> SyncReview:
    keys = tuple(dict.fromkeys((*library, *(_sync_key(change) for change in changes))))
    labels = ", ".join(dict.fromkeys(_review_label(key) for key in keys))
    documents = " and ".join(dict.fromkeys(change.document for change in changes))
    source = documents or "Library"
    return SyncReview(
        f"{source}: Review {labels} in Edit metadata. The file was not changed.", keys
    )


def pair_review(
    prepared: PreparedFileMetadata,
    *,
    allow_conversion: bool = False,
    reviewed_fields: frozenset[str] = frozenset(),
) -> SyncReview | None:
    """Filling an absent XML document must not pick a winner between existing values."""
    preview = prepared.preview
    conflicts = [
        c for c in preview.conflicts if not (c.selected == "library" and c.key in reviewed_fields)
    ]
    if conflicts:
        fields = ", ".join(
            "Summary" if c.key == "issue.description" else c.label for c in conflicts
        )
        return SyncReview(
            f"Review {fields} in Edit metadata. The existing file was not changed.",
            tuple(c.key for c in conflicts),
        )
    if preview.converts_to_cbz and not allow_conversion:
        return SyncReview("Convert this file to CBZ before synchronizing its metadata.")
    if preview.rating_confirmation:
        return SyncReview(
            "Confirm Content rating in Edit metadata. The file was not changed.",
            ("issue.content_rating",),
        )
    if len(preview.changes) >= 200:
        return SyncReview(
            "Review 200 or more XML changes in Edit metadata. The file was not changed."
        )
    if not preview.ready or not (preview.changes or prepared.library_only):
        return SyncReview("Open Edit metadata to check the file. No write was approved.")
    bound = prepared.target.binding.metadata.issues[0]
    expected = bound.values
    missing_document = any(c.field == "Document" for c in preview.changes)
    if prepared.gap_digest and prepared.embedded_fills:
        expected = expected.model_copy(
            update={key: getattr(prepared.issue.values, key) for key in prepared.embedded_fills}
        )
    if (
        prepared.target.binding.verified_collection
        and not expected.title
        and "title" not in bound.overrides
        and any(
            o.field == "title" and o.embedded_documents == ("MetronInfo.xml",)
            for o in prepared.issue.origins
        )
    ):
        expected = expected.model_copy(update={"title": prepared.issue.values.title})
    if "issue.characters" in prepared.comicinfo_corrections:
        expected = expected.model_copy(update={"characters": prepared.issue.values.characters})
    if (
        prepared.file_credits
        and "issue.credits" in prepared.comicinfo_corrections
        and missing_document
    ):
        from pullbox.schemas.metadata_credits import parse_credits

        expected = expected.model_copy(
            update={"credits": parse_credits((*(expected.credits or ()), *prepared.file_credits))}
        )
    if prepared.recovered_rating:
        expected = expected.model_copy(
            update={
                "age_rating": prepared.issue.values.age_rating,
                "content_rating": prepared.issue.values.content_rating,
            }
        )
    if (
        "issue.description" in prepared.comicinfo_corrections
        and "description" not in bound.overrides
    ):
        expected = expected.model_copy(update={"description": prepared.issue.values.description})
    library = tuple(
        f"issue.{key}"
        for key in MetadataValues.model_fields
        if getattr(expected, key) != getattr(prepared.issue.values, key)
        and (
            not missing_document
            or (
                key in LIBRARY_ISSUE_FIELDS
                and (getattr(expected, key) not in (None, "", ()) or key in bound.overrides)
            )
        )
    )
    blocked = []
    for change in preview.changes:
        if reviewed_fields and _sync_key(change) in reviewed_fields:
            continue
        if safe_sync_correction(prepared, change):
            continue
        if not missing_document:
            blocked.append(change)
            continue
        if change.before is None:
            continue
        # A verified Comic Vine issue marker may be appended to an existing Notes value.
        if (
            change.field == "ComicInfo/Notes[1]"
            and bound.comicvine_id
            and change.after
            and (
                len(change.after) < 500
                and re.fullmatch(
                    re.escape(change.before) + rf"\s+\[cv_issue_id:{bound.comicvine_id}\]",
                    change.after,
                )
            )
        ):
            continue
        blocked.append(change)
    return change_review(blocked, library) if blocked or library else None


def pair_review_reason(
    prepared: PreparedFileMetadata, *, allow_conversion: bool = False
) -> str | None:
    review = pair_review(prepared, allow_conversion=allow_conversion)
    return review.reason if review else None


async def inspect_issue_sync(session: AsyncSession, issue_id: int) -> PreparedFileMetadata | None:
    if not await enabled(session) or not await session.scalar(
        select(LibraryFile.id)
        .where(
            LibraryFile.issue_id == issue_id,
            LibraryFile.storage_mode == LibraryFileStorageMode.MANAGED,
            LibraryFile.file_format == FileFormat.CBZ,
        )
        .limit(1)
    ):
        return None
    state = await issue_editor_state(session, issue_id)
    return await prepare_file_metadata(
        session,
        issue_id,
        editor=ManagedIssueReview(library_revision=issue_library_revision(state), edits={}),
    )


async def inspect_after_identity_review(
    session: AsyncSession, issue_id: int
) -> PreparedFileMetadata | None:
    from pullbox.services.metadata_sync_identity import verify_embedded_issue

    files = (
        await session.execute(
            select(Issue.series_id, LibraryFile.id)
            .join(LibraryFile, LibraryFile.issue_id == Issue.id)
            .where(
                Issue.id == issue_id,
                LibraryFile.storage_mode == LibraryFileStorageMode.MANAGED,
                LibraryFile.file_format == FileFormat.CBZ,
            )
            .limit(2)
        )
    ).all()
    if len(files) != 1:
        return None
    series_id, file_id = files[0]
    if not await verify_embedded_issue(session, series_id, issue_id, file_id):
        return None
    return await inspect_issue_sync(session, issue_id)


async def queue_issue_refresh(
    session: AsyncSession,
    manager: JobQueueManager,
    username: str,
    issue_id: int,
    before: PreparedFileMetadata,
) -> Literal["current", "review", "queued"] | SyncReview | None:
    current = await issue_editor_state(session, issue_id)
    old = before.target.binding.metadata.issues[0].values
    fields = {
        key
        for key in (*LIBRARY_ISSUE_FIELDS, *MANAGED_LIST_FIELDS)
        if getattr(old, key) != getattr(current.issues[0].values, key)
    }
    if not await enabled(session):
        return None
    if (
        not before.preview.ready
        or before.preview.conflicts
        or before.preview.changes
        or before.rating_only
        or before.file_credits
        or before.check_embedded_gaps
    ):
        # The editor treats existing file-only data as a choice. Plain reconciliation
        # can preserve it when the other document and library fields are empty.
        candidate = await prepare_file_metadata(
            session, issue_id, check_catalog_count=True, automatic_pair=True
        )
        if (
            candidate.target.fingerprint != before.target.fingerprint
            or candidate.preview.file_id != before.preview.file_id
            or candidate.target.path != before.target.path
        ):
            return "review"
        if reason := pair_review(candidate):
            return reason
        await ensure_no_active_import_file_mutation(session)
        await manager.create_job(
            session,
            JobType.FILE_METADATA,
            f"Synchronize metadata: {candidate.preview.file_name}",
            {
                "issue_id": issue_id,
                "review_key": candidate.preview.review_key,
                "automatic_pair": True,
            },
            created_by=username,
        )
        await session.commit()
        return "queued"
    revision = issue_library_revision(current)
    opened = await prepare_file_metadata(
        session, issue_id, editor=ManagedIssueReview(library_revision=revision, edits={})
    )
    if (
        opened.target.fingerprint != before.target.fingerprint
        or opened.preview.file_id != before.preview.file_id
        or not opened.preview.editor_file_revision
        or opened.target.path != before.target.path
    ):
        return "review"
    if opened.preview.unchanged and opened.preview.ready and not opened.preview.conflicts:
        return "current"
    review: ManagedIssueReview
    if fields:
        review = RefreshedIssueReview(
            library_revision=revision,
            edits={},
            file_revision=opened.preview.editor_file_revision,
            refreshed_fields=tuple(sorted(fields)),
        )
    else:
        if (
            not opened.verified_reference_fields
            and not any(
                _verified_file_projection(opened, change) for change in opened.preview.changes
            )
            and not opened.genre_projection
            and not opened.arc_projection
        ):
            return "review"
        review = ManagedIssueReview(
            library_revision=revision,
            file_revision=opened.preview.editor_file_revision,
            edits={},
            sync_file=True,
        )
    prepared = await prepare_file_metadata(session, issue_id, editor=review)
    plan = prepared.preview
    if (
        not plan.ready
        or plan.conflicts
        or plan.rating_confirmation
        or plan.converts_to_cbz
        or not plan.changes
        or len(plan.changes) >= 200
        or not xml_changes_match(
            fields
            | ({"genres"} if prepared.genre_projection else set())
            | ({"story_arcs"} if prepared.arc_projection else set()),
            [
                c
                for c in plan.changes
                if c.field not in prepared.verified_reference_fields
                and not _verified_file_projection(prepared, c)
            ],
        )
    ):
        return "review"
    await ensure_no_active_import_file_mutation(session)
    await manager.create_job(
        session,
        JobType.FILE_METADATA,
        f"Synchronize metadata: {plan.file_name}",
        {
            "issue_id": issue_id,
            "review_key": plan.review_key,
            "editor": review.model_dump(mode="json"),
        },
        created_by=username,
    )
    await session.commit()
    return "queued"
