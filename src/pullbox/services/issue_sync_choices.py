"""Bounded gap fills and explicit suggestions for managed comic synchronization."""

from collections.abc import Container
from datetime import UTC, datetime
from xml.etree.ElementTree import Element

from pullbox.core.archive_metadata_fields import xml_credit_role
from pullbox.core.genres import normalize_genres
from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.core.metroninfo_schema import metron_credit_roles
from pullbox.schemas.issue_file_metadata import FileMetadataConflict, FileMetadataOption
from pullbox.schemas.issue_metadata_editor import (
    IssueMetadataEditorField,
    IssueMetadataEditorOption,
)
from pullbox.schemas.metadata_credits import parse_credits
from pullbox.schemas.metadata_labels import selectable_labels
from pullbox.schemas.metadata_snapshot import (
    ContentRating,
    FieldOrigin,
    MetadataSnapshot,
    field_domain,
)
from pullbox.services.archive_metadata_preservation import embedded_labels
from pullbox.services.archive_metadata_reconciliation import ArchiveMetadataReconciliation
from pullbox.services.issue_metadata_editor import custom_issue_value, display_editor_value
from pullbox.services.metadata_editor_origins import choice_proof
from pullbox.services.metadata_series_refresh_state import RefreshEntityState
from pullbox.services.summary_cleanup import suggest_summary_cleanup
from pullbox.services.summary_sync import collection_summary_source, summary_source


def repeated_labels(
    ci: Element, mi: Element, member: RefreshEntityState, issue: MetadataSnapshot, tag: str
) -> tuple[str, ...] | None:
    """None means no repetition; an empty tuple requires review without a suggestion."""
    nodes = ci.findall(tag)
    if not nodes:
        return None
    raw = nodes[0].text or ""
    labels = (
        embedded_labels(ci, tag) if '"' in raw else tuple(part.strip() for part in raw.split(","))
    )
    if len({name.casefold() for name in labels}) == len(labels):
        return None
    key = tag.lower()
    distinct = tuple(dict.fromkeys(labels))
    if (
        len(labels) > 128
        or not raw.isprintable()
        or not selectable_labels(distinct)
        or len(nodes) != 1
        or nodes[0].attrib
        or len(nodes[0])
        or mi.find(tag) is not None
        or getattr(member.values, key)
        or getattr(issue.values, key)
        or key in member.overrides
        or any(o.field == key for o in issue.origins)
        or (member.baseline and any(o.field == key for o in member.baseline.origins))
    ):
        return ()
    return distinct


def fill_characters(issue: MetadataSnapshot, names: tuple[str, ...]) -> MetadataSnapshot:
    origin = FieldOrigin(
        field="characters",
        domain=field_domain(issue.entity_kind, "characters"),
        observed_at=datetime.now(UTC),
        embedded_documents=("ComicInfo.xml",),
    )
    return issue.model_copy(
        update={
            "values": issue.values.model_copy(update={"characters": names}),
            "origins": (*issue.origins, origin),
        }
    )


def suggest_distinct_labels(
    issue_id: int,
    fields: list[IssueMetadataEditorField],
    conflict: FileMetadataConflict,
    raw: str,
    names: tuple[str, ...],
) -> None:
    field = next((f for f in fields if f.xml_conflict_key == conflict.key), None)
    if not field or not field.editable or field.overridden or field.current or conflict.options:
        return
    text = "\n".join(names)
    if conflict.key == "xml.Locations":
        conflict.note = (
            f"ComicInfo.xml: {raw}. Repeated names may belong to different places. "
            "Check the list below or edit Locations in Additional file fields."
        )
        conflict.combined_value = text
    elif conflict.key == "xml.Characters":
        proof = choice_proof(
            MetadataEntityKind.ISSUE, issue_id, "characters", text, "ComicInfo.xml"
        )
        field.options = [o for o in field.options if o.source != "ComicInfo.xml"]
        field.options.append(
            IssueMetadataEditorOption(source="ComicInfo.xml", value=text, proof=proof)
        )
        field.proposed = text
        conflict.options = [FileMetadataOption(source="ComicInfo.xml", value=text)]
        conflict.note = ""
        conflict.fill_source = "ComicInfo.xml"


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


def content_rating_choices(
    member: RefreshEntityState,
    fields: list[IssueMetadataEditorField],
    conflicts: list[FileMetadataConflict],
    recovered: ContentRating | None = None,
) -> None:
    """Expose file evidence as signed content-rating choices, not raw XML edits."""
    if any(f.key == "issue.content_rating" for f in fields):
        return  # Already a signed gap fill.
    xml = next((f for f in fields if f.key == "issue.age_rating"), None)
    if xml is None:
        return
    saved = member.values.content_rating
    current = saved.label if saved else ""
    options = []
    if saved:
        options.append(IssueMetadataEditorOption(source="library", value=current))
    for source in ("ComicInfo.xml", "MetronInfo.xml"):
        value = next((o.value for o in xml.options if o.source == source), "")
        if not value:
            continue
        valid = len(value) <= 128 and value.strip() == value and value.isprintable()
        options.append(
            IssueMetadataEditorOption(
                source=source,
                value=value,
                selectable=valid,
                proof=choice_proof(
                    MetadataEntityKind.ISSUE, member.local_id, "content_rating", value, source
                )
                if valid
                else None,
            )
        )
    conflict = next((c for c in conflicts if c.key == "xml.AgeRating"), None)
    if conflict:
        conflict.label = "Content rating"
        conflict.note = ""
        conflict.options = [
            FileMetadataOption(source=o.source, value=o.value, selectable=o.selectable)
            for o in options
        ]
    fields.append(
        IssueMetadataEditorField(
            key="issue.content_rating",
            label="Content rating",
            xml_conflict_key="xml.AgeRating",
            current=current,
            proposed=recovered.label if recovered else current,
            editable=True,
            options=options,
            differs=bool(conflict) or xml.differs,
        )
    )


def _validated(key: str, text: str) -> str:
    value = custom_issue_value(key, text)
    # Validate inputs before projection: a library-only role must not silently
    # authorize a gap fill or combination from an unrecognized file role.
    if key == "credits" and any(
        label and label.title() not in metron_credit_roles()
        for credit in parse_credits(value)
        for role in credit.role.split(", ")
        for label in xml_credit_role(role).split(", ")
    ):
        raise ValueError("Unsupported creator role")
    return display_editor_value(value)


def _combine(key: str, values: list[str]) -> str | None:
    if key == "genres":
        values = ["\n".join(normalize_genres(text.splitlines())) for text in values]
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
    comicvine_markers: tuple[str, ...] = (),
    verified_summary: bool = False,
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
        if key == "story_titles" and row.key == "xml.Stories":
            if not field.editable:
                row.note = field.reason
                continue
            row.note = "Choose the reading order to keep. This does not rename the issue."
            row.options = [
                FileMetadataOption(source=o.source, value=o.value, selectable=o.selectable)
                for o in field.options
                if o.source in ("library", "MetronInfo.xml")
            ]
            continue
        if key == "description" and (field.overridden or key in protected) and not row.note:
            texts = {o.source: o.value for o in field.options}
            if longer := collection_summary_source(
                field.current, texts.get("ComicInfo.xml"), texts.get("MetronInfo.xml")
            ):
                row.note = (
                    f"{longer} includes your full locked Summary plus the collected issues. "
                    f"Unlock Summary and choose {longer} to keep the list."
                )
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
                if _validated(key, text) == text:
                    row.fill_source = (
                        "ComicInfo.xml" if "ComicInfo.xml" in sources else "MetronInfo.xml"
                    )
            elif key == "description":
                texts = {o.source: o.value for o in options}
                source = summary_source(
                    field.current,
                    texts.get("ComicInfo.xml"),
                    texts.get("MetronInfo.xml"),
                    verified=verified_summary,
                )
                if source and _validated(key, texts[source]) == texts[source]:
                    row.fill_source = source
                elif (
                    archive
                    and "notes" not in protected
                    and "issue.notes" in by_key
                    and not any(c.key == "xml.Notes" for c in conflicts)
                ):
                    title = by_key.get("issue.title")
                    row.summary_cleanup = suggest_summary_cleanup(
                        field.current,
                        by_key["issue.notes"],
                        archive,
                        comicvine_id,
                        comicvine_markers=comicvine_markers,
                        verified=verified_summary,
                        issue_title=title.current if title and not title.differs else None,
                    )
            elif not field.current or any(o.source == "library" for o in row.options):
                row.combined_value = _combine(
                    key, ([field.current] if field.current else []) + values
                )
        except ValueError:
            # Leave unusual or unrepresentable values for explicit review.
            continue
