"""Selected series-field projection into the existing reconciled XML pair."""

from collections.abc import Iterable
from xml.etree import ElementTree as ET

from pydantic import ValidationError

from pullbox.core.archive_metadata import ArchiveMetadataFiles
from pullbox.core.archive_metadata_fields import (
    COMICINFO_ONLY_FORMATS,
    archive_format_label,
    archive_language_code,
)
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_xml import MetadataXmlError, parse_metadata_xml
from pullbox.core.metroninfo_schema import validate_metroninfo_xml
from pullbox.schemas.metadata_issue_arcs import ArcProjection
from pullbox.schemas.metadata_labels import (
    LABEL_XML_PATHS,
    MANAGED_LIST_FIELDS,
    METRON_TITLE_LISTS,
    GenreProjection,
)
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.schemas.series_publication_titles import MAX_PUBLICATION_TITLES, SeriesPublicationTitle
from pullbox.services.archive_metadata_preservation import (
    apply_issue_labels,
    apply_metron_labels,
    apply_universes,
    comicinfo_labels,
    managed_list_sync_states,
    preserved_roots,
    project_genres,
    rating_sync_state,
    review_preserved_fields,
    set_text,
)
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.services.archive_metadata_rendering import (
    ArchiveMetadataRenderError,
    RenderedArchiveMetadata,
    _identities,
    _validated_pair,
    project_file_pages,
    render_issue_pages,
)
from pullbox.services.archive_series_metadata import file_series_values, verified_metron_pair

FIELDS = {
    "title": "Series name",
    "publisher": "Publisher",
    "language": "Language",
    "genres": "Inherited genres",
    "format": "Publication format",
    "sort_title": "Series sort name",
    "year_start": "Series start year",
    "volume": "Series volume",
    "volume_count": "Total volumes",
    "publication_titles": "Alternate publication titles",
}
# Full refresh may fill gaps or advance proven provider lists. Manual projections must not.
REFRESH_ISSUE_FIELDS = frozenset({"content_rating", "story_arcs", *MANAGED_LIST_FIELDS})
REFRESH_FIELDS = frozenset(FIELDS).union(REFRESH_ISSUE_FIELDS)
REPLACEMENTS = {key: f"replace_{key}" for key in MANAGED_LIST_FIELDS}
INTERNAL_FIELDS = frozenset({"issue_count", *REFRESH_ISSUE_FIELDS, *REPLACEMENTS.values()})


class ProtectedPublicationTitlesError(ArchiveMetadataRenderError):
    """Carry editor-safe evidence for the preview, never XML or IDs in exception text."""

    def __init__(self, keys: Iterable[tuple[str, str]]) -> None:
        super().__init__("propagation_titles_identity")
        self.entries: list[SeriesPublicationTitle] = []
        self.not_shown = 0
        for name, language in keys:
            if len(self.entries) < MAX_PUBLICATION_TITLES:
                try:
                    self.entries.append(SeriesPublicationTitle(name=name, language=language))
                    continue
                except ValidationError:
                    pass
            self.not_shown += 1


def _publication_titles(parent: ET.Element, series: MetadataSnapshot) -> None:
    group = parent.find("AlternativeNames")
    titles = series.values.publication_titles
    if not titles and group is None:
        return
    if group is None:
        group = ET.SubElement(parent, "AlternativeNames")
    existing: dict[tuple[str, str], ET.Element] = {}
    for node in group:
        if node.tag != "AlternativeName" or len(node):
            raise ArchiveMetadataRenderError("propagation_titles_annotated")
        # MetronInfo defines omitted lang as English, regardless of the parent series language.
        key = (node.text or "", node.get("lang", "en"))
        if key in existing:
            raise ArchiveMetadataRenderError("propagation_titles_ambiguous")
        existing[key] = node
    ordered = []
    for title in titles or ():
        match = existing.pop((title.name, title.language), None)
        if match is None:
            match = ET.Element("AlternativeName", lang=title.language)
            match.text = title.name
        ordered.append(match)
    protected = [key for key, node in existing.items() if "id" in node.attrib]
    if protected:
        raise ProtectedPublicationTitlesError(protected)
    if (
        not titles
        and len(group)
        and not any(o.field == "publication_titles" and o.user_override for o in series.origins)
    ):
        raise ArchiveMetadataRenderError("propagation_titles_unset")
    if ordered:
        group[:] = ordered
    elif len(group):
        parent.remove(group)


def render_series_propagation(
    series: MetadataSnapshot,
    issue: MetadataSnapshot,
    files: ArchiveMetadataFiles,
    fields: frozenset[str],
    *,
    preserve_file_language: bool = False,
    genre_projection: GenreProjection | None = None,
    arc_projection: ArcProjection | None = None,
) -> RenderedArchiveMetadata:
    # Internal refresh projections are not selectable series fields.
    selected = fields - INTERNAL_FIELDS
    if not selected or not selected <= FIELDS.keys():
        raise ArchiveMetadataRenderError("invalid_choice")
    if not files.comicinfo.payload or not files.metroninfo.payload:
        raise ArchiveMetadataRenderError("propagation_pair_required")
    archive = reconcile_archive_metadata(files, story_baseline=issue)
    _identities(series, issue, archive)
    series = file_series_values(series, issue, archive)
    if "issue_count" in fields:
        previous = archive.comicinfo.series.issue_count
        current = series.values.issue_count
        other = archive.metroninfo.series.issue_count
        if not previous or not current:
            raise ArchiveMetadataRenderError("catalog_count_review")
        if previous < current and other is None:
            if not verified_metron_pair(series.identities, issue.identities, archive):
                raise ArchiveMetadataRenderError("catalog_count_review")
        elif other != (previous if previous <= current else None):
            raise ArchiveMetadataRenderError("catalog_count_review")
    if any(item.code != "unmapped_content" for item in archive.diagnostics):
        raise ArchiveMetadataRenderError("invalid_input")
    for document in (archive.comicinfo, archive.metroninfo):
        number = document.issue.issue_number_text
        if number is not None and normalize_issue_number_text(
            number
        ) != normalize_issue_number_text(issue.values.issue_number_text or ""):
            raise ArchiveMetadataRenderError("issue_number_conflict")
    conflicts = review_preserved_fields(
        files,
        {},
        genre_context=issue,
        content_rating=issue.values.content_rating,
        approved_rating=issue.values.age_rating,
    )
    if conflicts:
        raise ArchiveMetadataRenderError("unreconciled_field", conflicts[0].key)
    ci, mi = preserved_roots(files)
    if files.verified_collection and fields >= REFRESH_ISSUE_FIELDS:
        from pullbox.services.collection_titles import refresh_book_titles

        refresh_book_titles(ci, mi, issue)
    if genre_projection and "genres" in fields:
        project_genres(ci, mi, genre_projection)
    if arc_projection and "story_arcs" in fields:
        from pullbox.services.arc_inheritance import project_arcs

        project_arcs(ci, mi, arc_projection)
    if "content_rating" in fields:
        rating_state = rating_sync_state(ci, mi, issue)
        if rating_state == "conflict":
            raise ArchiveMetadataRenderError("library_value_conflict", "xml.AgeRating")
        if rating_state == "fill" and issue.values.content_rating:
            rating = issue.values.content_rating.file_rating
            assert rating
            for root, label in zip((ci, mi), rating.labels, strict=True):
                if label and root.findtext("AgeRating") != label:
                    set_text(root, "AgeRating", label)
    if not fields.isdisjoint(MANAGED_LIST_FIELDS):
        render_issue_pages(ci, mi, issue)
        for key, state in managed_list_sync_states(ci, mi, issue.values, issue).items():
            if key not in fields:
                continue
            if state == "conflict" and REPLACEMENTS[key] not in fields:
                tag = "Stories" if key == "story_titles" else key.capitalize()
                raise ArchiveMetadataRenderError("library_value_conflict", f"xml.{tag}")
            if key == "story_titles":
                apply_metron_labels(mi, METRON_TITLE_LISTS[key], issue.values.story_titles or ())
                continue
            if key == "universes":
                apply_universes(mi, issue.values.universes or ())
                continue
            names = getattr(issue.values, key)
            ci_path, mi_path = LABEL_XML_PATHS[key]
            if state == "conflict":
                apply_issue_labels(ci, mi, ci_path, mi_path, names)
                continue
            if not (ci.findtext(ci_path) or "").strip():
                set_text(ci, ci_path, comicinfo_labels(ci_path, names))
            if not mi.findall(mi_path):
                apply_metron_labels(mi, mi_path, names)
    titles_only = fields == {"publication_titles"}
    if titles_only:
        # The general writer normalizes legacy IDs and schema hints. A titles-only
        # approval cannot also authorize those changes.
        original = parse_metadata_xml(
            files.metroninfo.payload, root_name="MetronInfo", preserve_misc=True
        )
        if ET.tostring(original) != ET.tostring(mi):
            try:
                validate_metroninfo_xml(files.metroninfo.payload)
            except MetadataXmlError as exc:
                raise ArchiveMetadataRenderError("propagation_titles_legacy_xml") from exc
            mi = original
    parent = mi.find("Series")
    if parent is None:
        parent = ET.SubElement(mi, "Series")
    # Unlike an explicit editor clear, a gap in the series catalog is not an
    # instruction to erase a value that either document already supplies.
    language = archive_language_code(series.values.language) or series.values.language
    if (
        preserve_file_language
        and not language
        and not any(o.field == "language" and o.user_override for o in series.origins)
    ):
        # The reconciled value is absent when the two documents disagree.
        language = archive_language_code(archive.series.language)
    embedded = {
        "publisher": (ci.findtext("Publisher"), mi.findtext("Publisher/Name")),
        "language": (ci.findtext("LanguageISO"), parent.get("lang")),
        "year_start": (parent.findtext("StartYear"),),
        "volume": (parent.findtext("Volume"),),
    }
    for field, values in embedded.items():
        value = language if field == "language" else getattr(series.values, field)
        if (
            field in fields
            and (value is None or (isinstance(value, str) and not value.strip()))
            and any(values)
            and not (
                value is None and any(o.field == field and o.user_override for o in series.origins)
            )
        ):
            raise ArchiveMetadataRenderError("propagation_value_unset", field)
    if "publication_titles" in fields:
        _publication_titles(parent, series)
    for field, ci_tag, mi_tag in (
        ("title", "Series", "Name"),
        ("sort_title", None, "SortName"),
        ("year_start", None, "StartYear"),
        ("volume", None, "Volume"),
        ("volume_count", None, "VolumeCount"),
        ("issue_count", "Count", "IssueCount"),
    ):
        if field not in fields:
            continue
        value = getattr(series.values, field)
        if field == "title" and not value:
            raise ArchiveMetadataRenderError("missing_series_title")
        if (
            field == "volume_count"
            and value is None
            and parent.find(mi_tag) is not None
            and not any(o.field == field and o.user_override for o in series.origins)
        ):
            raise ArchiveMetadataRenderError("propagation_volume_count_unset")
        if field == "year_start" and value is not None:
            value = f"{value:04d}"
        if ci_tag:
            set_text(ci, ci_tag, value)
        set_text(parent, mi_tag, value)
    if "language" in fields:
        set_text(ci, "LanguageISO", language)
        if language:
            parent.set("lang", language)
        else:
            parent.attrib.pop("lang", None)
    if "format" in fields:
        value = series.values.archive_format or series.values.series_type
        set_text(ci, "Format", archive_format_label(value))
        set_text(
            parent,
            "Format",
            None if value in COMICINFO_ONLY_FORMATS else archive_format_label(value),
        )
    if "publisher" in fields:
        publisher = mi.find("Publisher")
        value = series.values.publisher
        if publisher is not None and publisher.get("id") and publisher.findtext("Name") != value:
            raise ArchiveMetadataRenderError("resource_metadata_change", "publisher")
        if value:
            if publisher is None:
                publisher = ET.SubElement(mi, "Publisher")
            set_text(publisher, "Name", value)
        elif publisher is not None:
            if publisher.attrib or publisher.find("Imprint") is not None:
                raise ArchiveMetadataRenderError("unsupported_content", "Publisher")
            mi.remove(publisher)
        set_text(ci, "Publisher", value)
    # Check the original summaries only after the series-field safeguards.
    # New discrepancies in the generated pair must still fail validation.
    if any(d.entity == "issue" and d.field == "description" for d in archive.differences):
        raise ArchiveMetadataRenderError("unreconciled_field", "issue.description")
    pages_changed = project_file_pages(ci, mi, files.file_page_count)
    return _validated_pair(
        ci,
        mi,
        story_baseline=issue,
        legacy_artist_projection=files.legacy_artist_projection,
        verified_collection=files.verified_collection,
        original_comicinfo=files.comicinfo.payload if titles_only and not pages_changed else None,
    )
