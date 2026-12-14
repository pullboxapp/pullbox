"""Suggestions for the interactive Issue editor, never write approvals."""

from collections.abc import Container
from datetime import UTC, datetime

from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.core.metroninfo_schema import metron_credit_roles
from pullbox.schemas.issue_file_metadata import FileMetadataConflict, FileMetadataOption
from pullbox.schemas.issue_metadata_editor import (
    IssueMetadataEditorField,
    IssueMetadataEditorOption,
)
from pullbox.schemas.metadata_credits import parse_credits
from pullbox.schemas.metadata_snapshot import (
    ContentRating,
    FieldOrigin,
    MetadataSnapshot,
    field_domain,
)
from pullbox.services.archive_metadata_reconciliation import ArchiveMetadataReconciliation
from pullbox.services.issue_metadata_editor import custom_issue_value, display_editor_value
from pullbox.services.metadata_editor_origins import choice_proof
from pullbox.services.metadata_series_refresh_state import RefreshEntityState
from pullbox.services.summary_cleanup import suggest_summary_cleanup
from pullbox.services.summary_sync import summary_source


def fill_content_rating(
    member: RefreshEntityState,
    issue: MetadataSnapshot,
    rating: ContentRating,
    conflicts: list[FileMetadataConflict],
    fields: list[IssueMetadataEditorField] | None,
) -> MetadataSnapshot:
    """Fill only an untouched gap. The editor must submit the signed suggestion."""
    keys = {"content_rating", "age_rating"}
    if (
        member.values.content_rating is not None
        or issue.values.content_rating is not None
        or issue.values.age_rating is not None
        or member.overrides.intersection(keys)
        or any(o.field in keys for o in issue.origins)
    ):
        return issue
    origin = FieldOrigin(
        field="content_rating",
        domain=field_domain(issue.entity_kind, "content_rating"),
        observed_at=datetime.now(UTC),
        embedded_documents=("ComicInfo.xml",),
    )
    filled = issue.model_copy(
        update={
            "values": issue.values.model_copy(update={"content_rating": rating}),
            "origins": (*issue.origins, origin),
        }
    )
    if fields is None:
        return filled
    label = rating.label
    proof = choice_proof(
        MetadataEntityKind.ISSUE, member.local_id, "content_rating", label, "ComicInfo.xml"
    )
    fields.append(
        IssueMetadataEditorField(
            key="issue.content_rating",
            label="Content rating",
            current="",
            proposed=label,
            editable=True,
            options=[IssueMetadataEditorOption(source="ComicInfo.xml", value=label, proof=proof)],
        )
    )
    conflicts.append(
        FileMetadataConflict(
            key="issue.content_rating",
            label="Content rating",
            options=[FileMetadataOption(source="ComicInfo.xml", value=label)],
        )
    )
    return filled


def _validated(key: str, text: str) -> str:
    value = custom_issue_value(key, text)
    if key == "credits" and any(
        role and role.title() not in metron_credit_roles()
        for credit in parse_credits(value)
        for role in credit.role.split(", ")
    ):
        raise ValueError("Unsupported creator role")
    return display_editor_value(value)


def _combine(key: str, values: list[str]) -> str | None:
    if key not in {"credits", "genres", "tags"} or len(set(values)) < 2:
        return None
    unique: dict[str, str] = {}
    for text in values:
        for line in text.splitlines():
            # Credit normalization merges roles for an exact creator name.
            unique.setdefault(line if key == "credits" else line.casefold(), line)
    combined = _validated(key, "\n".join(unique.values()))
    return None if combined in values else combined


def suggest_sync_choices(
    conflicts: list[FileMetadataConflict],
    fields: list[IssueMetadataEditorField],
    protected: Container[str],
    *,
    archive: ArchiveMetadataReconciliation | None = None,
    comicvine_id: int | None = None,
) -> None:
    """Offer only lossless edits backed by the same file options as the editor."""
    by_key = {f.key: f for f in fields}
    by_key.update({f.xml_conflict_key: f for f in fields if f.xml_conflict_key})
    for row in conflicts:
        field = by_key.get(row.key)
        if not field or row.key.startswith("series."):
            continue
        key = field.key.removeprefix("issue.")
        row.label = field.label
        if key in {"genres", "tags"} and row.options:
            row.note = ""
        if (
            not field.editable
            or field.overridden
            or key in protected
            or field.reset_only
            or not row.options
            or row.selected
            or row.note
            or any(not option.selectable for option in row.options)
        ):
            continue
        sources = {o.source for o in row.options if o.source != "library"}
        options = [o for o in field.options if o.source != "library" and o.value]
        if (
            not options
            or {o.source for o in options} != sources
            or any(not o.selectable or not o.proof for o in options)
        ):
            continue
        values = [o.value for o in options]
        try:
            if not field.current and len(set(values)) == 1 and row.key.startswith("issue."):
                text = values[0]
                if key == "page_count" and not text.isdecimal():
                    continue
                if _validated(key, text) == text:
                    row.fill_source = (
                        "ComicInfo.xml" if "ComicInfo.xml" in sources else "MetronInfo.xml"
                    )
            elif key == "description":
                texts = {o.source: o.value for o in options}
                source = summary_source(
                    field.current, texts.get("ComicInfo.xml"), texts.get("MetronInfo.xml")
                )
                if source and _validated(key, texts[source]) == texts[source]:
                    row.fill_source = source
                elif (
                    archive
                    and "notes" not in protected
                    and "issue.notes" in by_key
                    and not any(c.key == "xml.Notes" for c in conflicts)
                ):
                    row.summary_cleanup = suggest_summary_cleanup(
                        field.current, by_key["issue.notes"], archive, comicvine_id
                    )
            elif not field.current or any(o.source == "library" for o in row.options):
                row.combined_value = _combine(
                    key, ([field.current] if field.current else []) + values
                )
        except ValueError:
            # Leave unusual or unrepresentable values for explicit review.
            continue
