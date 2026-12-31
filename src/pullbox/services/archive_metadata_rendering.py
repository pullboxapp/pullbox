"""Render coordinated metadata without authorizing filesystem or identity changes."""

import re
from dataclasses import dataclass
from xml.etree import ElementTree as ET

from pullbox.core.archive_metadata import ArchiveMetadataFiles, MetadataFile
from pullbox.core.archive_metadata_fields import (
    COMICINFO_ONLY_FORMATS as _COMICINFO_ONLY_FORMATS,
)
from pullbox.core.archive_metadata_fields import (
    COMICINFO_ROLES,
    archive_issue_identities,
    archive_issue_title,
    archive_language_code,
    comicinfo_credits,
    comicinfo_credits_match,
    cover_import_credits,
    distinct_penciller_billing,
    xml_credits,
)
from pullbox.core.archive_metadata_fields import archive_format_label as _format_text
from pullbox.core.comicinfo_text import (
    COMICINFO_ONLY_TAGS,
    FLAG_CHOICES,
    METRON_ONLY_TAGS,
    comicinfo_text_ids,
    embedded_comicinfo_value,
)
from pullbox.core.issue_barcodes import NATIVE_BARCODES
from pullbox.core.issue_community_rating import annotated_rating, embedded_score
from pullbox.core.issue_notes import UneditableNotesError, document_notes, with_note_markers
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.metadata_xml import MetadataXmlError, parse_metadata_xml
from pullbox.core.metroninfo_schema import metron_credit_roles, validate_metroninfo_xml
from pullbox.schemas.issue_file_metadata import PublisherIdRemoval, SharedXmlChoices
from pullbox.schemas.issue_metadata_editor import (
    HIDDEN_ISSUE_XML_FIELDS,
    EditorXmlField,
    IdentityWrite,
)
from pullbox.schemas.metadata_issue_arcs import ArcProjection, comicinfo_arcs
from pullbox.schemas.metadata_issue_prices import project_prices, xml_prices_match
from pullbox.schemas.metadata_labels import LABEL_XML_PATHS, METRON_TITLE_LISTS, GenreProjection
from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues
from pullbox.services.archive_metadata_links import DocumentLinks, project_issue_pages
from pullbox.services.archive_metadata_preservation import (
    ArchiveMetadataRenderError as ArchiveMetadataRenderError,
)
from pullbox.services.archive_metadata_preservation import (
    apply_issue_labels,
    apply_metron_labels,
    apply_prices,
    apply_reviewed_arcs,
    apply_universes,
    coordinate_preserved_fields,
    editor_arc_value,
    embedded_labels,
    embedded_metron_titles,
    embedded_prices,
    embedded_universes,
    metron_simple_text,
    preserved_roots,
    project_genres,
    set_reviewed_imprint,
    set_text,
)
from pullbox.services.archive_metadata_reconciliation import (
    ArchiveMetadataReconciliation,
    reconcile_archive_metadata,
)

_SOURCES = {
    IdentityNamespace.COMICVINE: "Comic Vine",
    IdentityNamespace.METRON: "Metron",
    IdentityNamespace.GCD: "Grand Comics Database",
}
_SERIES_PATHS = {
    "title": ("Series", "Name"),
    "sort_title": (None, "SortName"),
    "year_start": (None, "StartYear"),
    "volume": (None, "Volume"),
    "series_type": ("Format", "Format"),
    "issue_count": ("Count", "IssueCount"),
}
_ISSUE_PATHS = {
    "issue_number_text": ("Number", "Number"),
    "description": ("Summary", "Summary"),
    "store_date": (None, "StoreDate"),
}


@dataclass(frozen=True)
class RenderedArchiveMetadata:
    comicinfo: bytes
    metroninfo: bytes


def render_archive_metadata(
    series: MetadataSnapshot,
    issue: MetadataSnapshot,
    files: ArchiveMetadataFiles,
    *,
    primary_identity: ExternalIdentityRef | None = None,
    previous_series: MetadataSnapshot | None = None,
    previous_issue: MetadataSnapshot | None = None,
    replace_managed: bool = False,
    shared_choices: SharedXmlChoices | None = None,
    preserve_genre_variants: bool = False,
    preserved_summaries: tuple[str | None, str | None] | None = None,
    preserve_hidden_fields: bool = False,
    genre_projection: GenreProjection | None = None,
    arc_projection: ArcProjection | None = None,
    reviewed_xml_fields: frozenset[EditorXmlField] = frozenset(),
    propagation_fields: frozenset[str] | None = None,
    identity_only: IdentityWrite = False,
    unlink_issue: bool = False,
    publisher_id_removal: PublisherIdRemoval | None = None,
) -> RenderedArchiveMetadata:
    """Render both documents from bound snapshots; this is not write permission.

    The caller must independently bind the issue and its parent, assemble local
    metadata into these snapshots, and authorize the eventual file operation.
    Previous managed baselines authorize refresh only while XML is unchanged.
    """
    if unlink_issue:
        from pullbox.services.issue_unlink_xml import unlink_pair

        if previous_issue is None or identity_only or propagation_fields is not None:
            raise ArchiveMetadataRenderError("invalid_baseline")
        return unlink_pair(
            previous_series or series,
            previous_issue,
            issue,
            files,
            series if previous_series else None,
        )
    if identity_only:
        from pullbox.services.issue_provider_id_review import corrected_pair

        return corrected_pair(series, issue, files, remove=identity_only == "remove")
    if propagation_fields is not None:
        from pullbox.services.series_metadata_propagation_rendering import render_series_propagation

        return render_series_propagation(
            series,
            issue,
            files,
            propagation_fields,
            preserve_file_language=True,
            genre_projection=genre_projection,
            arc_projection=arc_projection,
        )
    from pullbox.core.metadata_plain_text import plain_description_snapshot
    from pullbox.services.archive_series_metadata import archive_render_series

    series = archive_render_series(series)
    issue = plain_description_snapshot(issue)
    if previous_issue is not None:
        previous_issue = plain_description_snapshot(previous_issue)
    if previous_series is not None:
        previous_series = archive_render_series(previous_series)
    if (
        series.entity_kind is not MetadataEntityKind.SERIES
        or issue.entity_kind is not MetadataEntityKind.ISSUE
    ):
        raise ArchiveMetadataRenderError("invalid_snapshot")
    for current, previous in ((series, previous_series), (issue, previous_issue)):
        if previous is not None and (
            previous.entity_kind != current.entity_kind
            or not set(previous.identities) <= set(current.identities)
        ):
            raise ArchiveMetadataRenderError("invalid_baseline")
    archive = reconcile_archive_metadata(
        files, story_baseline=issue, import_credits=issue.values.credits
    )
    _identities(series, issue, archive)
    if any(item.code != "unmapped_content" for item in archive.diagnostics):
        raise ArchiveMetadataRenderError("invalid_input")
    title = archive_issue_title(issue.values.title)
    if title != issue.values.title:
        issue = issue.model_copy(
            update={"values": issue.values.model_copy(update={"title": title})}
        )
    ci, mi = preserved_roots(files, allow_price_review="prices" in reviewed_xml_fields)
    issue_ids = archive_issue_identities(issue.identities)
    primary = _primary(issue_ids, archive, primary_identity)
    _namespace_guard(mi, archive, primary)
    keep_summary = preserved_summaries is not None
    if keep_summary and (
        preserved_summaries != (ci.findtext("Summary"), mi.findtext("Summary"))
        or any(o.field == "description" and o.user_override for o in issue.origins)
    ):
        raise ArchiveMetadataRenderError("approval_changed", "Summary")
    _guard_values(
        series,
        issue,
        archive,
        previous_series,
        previous_issue,
        replace_managed,
        keep_summary=keep_summary,
    )
    for field, tag in (("series_type", "Format"), ("issue_count", "Count")):
        text = ci.findtext(tag)
        old_value: str | int | None = text
        if text and field == "issue_count":
            if len(text) > 10 or not text.isascii() or not text.isdecimal():
                raise ArchiveMetadataRenderError("invalid_input", tag)
            old_value = int(text)
        comparison = getattr(series.values, field)
        if field == "series_type":
            old_value, comparison = _format_text(text), _format_text(series.values.series_type)
        if (
            text
            and old_value != comparison
            and not _authorized(series, previous_series, field, old_value, replace_managed)
        ):
            raise ArchiveMetadataRenderError("unreconciled_field", field)
    native = archive.metroninfo
    keep_stories = (
        files.verified_collection
        or issue.independent_story_titles
        or bool(native.metron and native.metron.stories and native.issue.title is None)
    )
    if publisher_id_removal is not None:
        from pullbox.services.archive_series_metadata import verified_publisher_pair

        publisher = mi.find("Publisher")
        if (
            publisher is None
            or publisher.get("id") != publisher_id_removal.id
            or publisher.findtext("Name") != publisher_id_removal.brand
            or series.values.publisher != publisher_id_removal.publisher
            or series.values.publisher == publisher_id_removal.brand
            or not any(o.field == "publisher" and o.user_override for o in series.origins)
            or not verified_publisher_pair(series, issue, archive)
        ):
            raise ArchiveMetadataRenderError("approval_changed")
        del publisher.attrib["id"]
    _render_core(series, issue, ci, mi, keep_stories=keep_stories, keep_summary=keep_summary)
    project_file_pages(ci, mi, files.file_page_count)
    _render_ids(series, issue_ids, ci, mi, primary)
    protected = {o.field for o in issue.origins if o.user_override}
    if not reviewed_xml_fields <= protected:
        raise ArchiveMetadataRenderError("invalid_choice")
    if preserve_hidden_fields:
        protected.difference_update(HIDDEN_ISSUE_XML_FIELDS - reviewed_xml_fields)
    _render_credits(issue, archive, ci, mi, reviewed="credits" in reviewed_xml_fields)
    if "web_links" in protected:
        try:
            links = DocumentLinks.read(ci, mi, issue.reference_pages)
            desired_links = issue.values.web_links or ()
            if "web_links" in reviewed_xml_fields:
                before_links = _document_ids(ci)
                links.apply(ci, mi, desired_links)
                if _document_ids(ci) != before_links:
                    raise ArchiveMetadataRenderError("comicinfo_text_identity_change", "Web")
            elif links.comicinfo != desired_links or links.metron != desired_links:
                raise ArchiveMetadataRenderError("label_override_changed", "Web")
        except ArchiveMetadataRenderError:
            raise
        except ValueError as exc:
            raise ArchiveMetadataRenderError("label_override_changed", "Web") from exc
    render_issue_pages(ci, mi, issue)
    if protected.intersection(COMICINFO_ONLY_TAGS):
        _render_comicinfo_fields(ci, issue.values, protected, reviewed_xml_fields)
    for barcode, child in NATIVE_BARCODES.items():
        if barcode not in protected:
            continue
        try:
            existing = metron_simple_text(mi, f"GTIN/{child}")
        except ValueError as exc:
            raise ArchiveMetadataRenderError("label_override_changed", child) from exc
        desired = getattr(issue.values, barcode)
        parent = mi.find("GTIN")
        if existing == desired and not (
            barcode in reviewed_xml_fields
            and desired is None
            and mi.find(f"GTIN/{child}") is not None
        ):
            continue
        if barcode not in reviewed_xml_fields:
            raise ArchiveMetadataRenderError("label_override_changed", child)
        if parent is None:
            parent = ET.SubElement(mi, "GTIN")
        set_text(parent, child, desired)
        if not len(parent) and not parent.attrib and not (parent.text or "").strip():
            mi.remove(parent)
    for metron_field, tag in METRON_ONLY_TAGS.items():
        if metron_field == "collection_title" and metron_field not in reviewed_xml_fields:
            continue
        if metron_field not in protected:
            continue
        try:
            existing = metron_simple_text(mi, tag)
        except ValueError as exc:
            raise ArchiveMetadataRenderError("label_override_changed", tag) from exc
        desired = getattr(issue.values, metron_field)
        reviewed = metron_field in reviewed_xml_fields
        if existing != desired or (reviewed and mi.find(tag) is not None and desired is None):
            if not reviewed:
                raise ArchiveMetadataRenderError("label_override_changed", tag)
            set_text(mi, tag, desired)
    if files.verified_collection and "collection_title" not in reviewed_xml_fields:
        from pullbox.services.collection_titles import project_collection_title

        project_collection_title(
            mi, issue, previous=previous_issue, comic_title=archive.comicinfo.issue.title
        )
    if "prices" in protected:
        try:
            prices = embedded_prices(mi)
            xml_prices = project_prices(issue.values.prices or (), prices)
        except ValueError as exc:
            raise ArchiveMetadataRenderError("label_override_changed", "Prices") from exc
        if "prices" in reviewed_xml_fields:
            if not xml_prices_match(prices, xml_prices) or not prices:
                apply_prices(mi, xml_prices)
        elif not xml_prices_match(prices, xml_prices):
            raise ArchiveMetadataRenderError("label_override_changed", "Prices")
    if "universes" in protected:
        try:
            universes = embedded_universes(mi)
        except ValueError as exc:
            raise ArchiveMetadataRenderError("label_override_changed", "Universes") from exc
        if "universes" in reviewed_xml_fields:
            if universes != issue.values.universes or not universes:
                apply_universes(mi, issue.values.universes or ())
        elif universes != issue.values.universes:
            raise ArchiveMetadataRenderError("label_override_changed", "Universes")
    for field, path in METRON_TITLE_LISTS.items():
        if field not in protected:
            continue
        container = path.split("/")[0]
        try:
            titles = embedded_metron_titles(mi, path)
        except ValueError as exc:
            raise ArchiveMetadataRenderError("label_override_changed", container) from exc
        desired_titles = getattr(issue.values, field) or ()
        if field in reviewed_xml_fields:
            if titles != desired_titles or not desired_titles:
                apply_metron_labels(mi, path, desired_titles)
        elif titles != desired_titles:
            raise ArchiveMetadataRenderError("label_override_changed", container)
    if "community_rating" in protected:
        _render_community_rating(
            ci, mi, issue.values.community_rating, "community_rating" in reviewed_xml_fields
        )
    if "notes" in protected:
        for root in (ci, mi):
            try:
                note = document_notes(root)
                if note.prose == issue.values.notes:
                    continue
                if "notes" not in reviewed_xml_fields:
                    raise ArchiveMetadataRenderError("label_override_changed", "Notes")
                replacement = note.replace(issue.values.notes)
            except UneditableNotesError as exc:
                code = (
                    "unsafe_note_edit"
                    if "notes" in reviewed_xml_fields
                    else "label_override_changed"
                )
                raise ArchiveMetadataRenderError(code, "Notes") from exc
            set_text(root, "Notes", replacement)
    rating = issue.values.age_rating
    ratings = rating.labels if rating else (None, None)
    if "age_rating" in reviewed_xml_fields:
        set_text(ci, "AgeRating", ratings[0])
        set_text(mi, "AgeRating", ratings[1])
    elif (
        "age_rating" in protected
        and (ci.findtext("AgeRating"), mi.findtext("AgeRating")) != ratings
    ):
        # A saved correction is not fresh approval to replace externally changed metadata.
        raise ArchiveMetadataRenderError("rating_override_changed", "AgeRating")
    if "imprint" in reviewed_xml_fields:
        set_reviewed_imprint(mi, issue.values.imprint)
        set_text(ci, "Imprint", issue.values.imprint)
    elif "imprint" in protected and (
        ci.findtext("Imprint") != issue.values.imprint
        or mi.findtext("Publisher/Imprint") != issue.values.imprint
    ):
        raise ArchiveMetadataRenderError("label_override_changed", "Imprint")
    for field, (ci_path, mi_path) in LABEL_XML_PATHS.items():
        if field == "genres" and genre_projection:
            project_genres(ci, mi, genre_projection)
            continue
        values = getattr(issue.values, field) or ()
        if field in reviewed_xml_fields:
            apply_issue_labels(ci, mi, ci_path, mi_path, values)
        elif field in protected and (
            embedded_labels(ci, ci_path) != values or embedded_labels(mi, mi_path) != values
        ):
            raise ArchiveMetadataRenderError("label_override_changed", ci_path)
    arcs = issue.values.story_arcs or ()
    if arc_projection:
        from pullbox.services.arc_inheritance import project_arcs

        project_arcs(ci, mi, arc_projection)
    elif "story_arcs" in reviewed_xml_fields:
        apply_reviewed_arcs(ci, mi, arcs)
    elif "story_arcs" in protected and (
        (editor_arc_value(ci, comicinfo=True) or ()) != comicinfo_arcs(arcs)
        or (editor_arc_value(mi, comicinfo=False) or ()) != arcs
    ):
        raise ArchiveMetadataRenderError("label_override_changed", "StoryArc")
    coordinate_preserved_fields(
        ci,
        mi,
        shared_choices,
        preserve_tags=preserve_hidden_fields and "tags" not in reviewed_xml_fields,
        genre_context=issue if preserve_genre_variants else None,
        content_rating=issue.values.content_rating,
        approved_rating=rating,
    )
    return _validated_pair(
        ci,
        mi,
        story_baseline=issue,
        legacy_artist_projection=files.legacy_artist_projection,
        verified_collection=files.verified_collection,
        reviewed_summary=issue.values.description if "description" in protected else None,
        preserved_summaries=preserved_summaries,
    )


def _document_ids(ci: ET.Element) -> tuple[set[str], set[str]]:
    # Wrapper matching reads neighboring elements together, ignoring comments and PIs.
    root = ci
    if any(not isinstance(node.tag, str) for node in ci.iter()):
        try:
            root = parse_metadata_xml(ET.tostring(ci, encoding="utf-8"), root_name="ComicInfo")
        except MetadataXmlError as exc:
            raise ArchiveMetadataRenderError("invalid_output") from exc
    return comicinfo_text_ids(" ".join(root.itertext()))


def _render_comicinfo_fields(
    ci: ET.Element, values: MetadataValues, protected: set[str], reviewed: frozenset[EditorXmlField]
) -> None:
    for field, tag in COMICINFO_ONLY_TAGS.items():
        if field not in protected:
            continue
        if field == "series_groups" and field not in reviewed:
            # A historical library lock is not permission to change the file's grouping.
            continue
        try:
            raw = ci.findtext(tag)
            existing = embedded_comicinfo_value(field, raw)
        except ValueError as exc:
            raise ArchiveMetadataRenderError("label_override_changed", tag) from exc
        desired = getattr(values, field)
        explicit_empty = field in reviewed and (
            (desired is None and raw is not None) or (field in FLAG_CHOICES and raw == "")
        )
        if existing == desired and not explicit_empty:
            continue
        if field not in reviewed:
            raise ArchiveMetadataRenderError("label_override_changed", tag)
        before = _document_ids(ci)
        set_text(ci, tag, ", ".join(desired) if field == "series_groups" and desired else desired)
        if before != _document_ids(ci):
            raise ArchiveMetadataRenderError("comicinfo_text_identity_change", tag)


def _render_community_rating(
    ci: ET.Element, mi: ET.Element, score: str | None, reviewed: bool
) -> None:
    if not reviewed:
        if any(embedded_score(root) != score for root in (ci, mi)):
            raise ArchiveMetadataRenderError("label_override_changed", "CommunityRating")
        return
    if annotated_rating(mi):
        raise ArchiveMetadataRenderError("unsupported_content", "CommunityRating")
    if embedded_score(ci) != score:
        set_text(ci, "CommunityRating", score)
    if embedded_score(mi) == score:
        return
    node = mi.find("CommunityRating")
    if node is not None:
        mi.remove(node)
    if score is not None:
        # A changed average is a correction, not the result of the old votes.
        ET.SubElement(ET.SubElement(mi, "CommunityRating"), "AverageRating").text = score


def _identities(
    series: MetadataSnapshot, issue: MetadataSnapshot, archive: ArchiveMetadataReconciliation
) -> None:
    verified = {identity for snapshot in (series, issue) for identity in snapshot.identities}
    if archive.identity_conflicts:
        raise ArchiveMetadataRenderError("identity_conflict")
    for item in archive.evidence:
        identity = item.identity
        if any(
            (identity.namespace, identity.entity_kind) == (target.namespace, target.entity_kind)
            and identity != target
            for target in verified
        ):
            raise ArchiveMetadataRenderError("identity_conflict")
        if identity not in verified:
            raise ArchiveMetadataRenderError("unverified_identity")


def _primary(
    identities: tuple[ExternalIdentityRef, ...],
    archive: ArchiveMetadataReconciliation,
    requested: ExternalIdentityRef | None,
) -> ExternalIdentityRef | None:
    if any(identity.namespace not in _SOURCES for identity in identities):
        raise ArchiveMetadataRenderError("unsupported_identity")
    if requested is not None:
        if requested not in identities:
            raise ArchiveMetadataRenderError("invalid_primary_identity")
        return requested
    data = archive.metroninfo.metron
    if data is not None:
        for item in data.identities:
            if item.primary and item.evidence.identity in identities:
                return item.evidence.identity
    if len(identities) > 1:
        raise ArchiveMetadataRenderError("primary_identity_required")
    return next(iter(identities), None)


def _namespace_guard(
    mi: ET.Element, archive: ArchiveMetadataReconciliation, primary: ExternalIdentityRef | None
) -> None:
    old = archive.metroninfo.metron
    namespace = primary.namespace if primary is not None else (old.primary_source if old else None)
    if (
        old is not None
        and old.primary_source != namespace
        and any("id" in node.attrib for node in mi.iter() if node.tag != "Series")
    ):
        raise ArchiveMetadataRenderError("resource_namespace_change")


def _authorized(
    snapshot: MetadataSnapshot,
    previous: MetadataSnapshot | None,
    field: str,
    existing: object,
    replace_managed: bool,
    *,
    comicinfo: bool = False,
) -> bool:
    if any(origin.field == field and origin.user_override for origin in snapshot.origins):
        return True
    baseline = getattr(previous.values, field) if previous is not None else None
    if field == "series_type" and previous is not None:
        baseline = _format_text(previous.values.series_type)
    if field == "credits" and previous is not None and previous.values.credits is not None:
        project = comicinfo_credits if comicinfo else xml_credits
        baseline = project(previous.values.credits)
    return bool(
        replace_managed
        and previous is not None
        and baseline == existing
        and any(origin.field == field and origin.source is not None for origin in previous.origins)
        and any(origin.field == field and origin.source is not None for origin in snapshot.origins)
    )


def _guard_values(
    series: MetadataSnapshot,
    issue: MetadataSnapshot,
    archive: ArchiveMetadataReconciliation,
    previous_series: MetadataSnapshot | None,
    previous_issue: MetadataSnapshot | None,
    replace_managed: bool,
    *,
    keep_summary: bool = False,
) -> None:
    for document, values in (("ComicInfo", archive.comicinfo), ("MetronInfo", archive.metroninfo)):
        for snapshot, existing, previous in (
            (series, values.series, previous_series),
            (issue, values.issue, previous_issue),
        ):
            for field in MetadataValues.model_fields:
                if keep_summary and snapshot is issue and field == "description":
                    continue
                old, new = getattr(existing, field), getattr(snapshot.values, field)
                if field == "page_count":
                    continue
                if old is None:
                    continue
                if field == "prices":
                    # Not a core scalar: only the reviewed country/amount projection
                    # above can write Prices. Otherwise retain the original XML.
                    continue
                if field == "issue_number_text":
                    try:
                        equal = new is not None and normalize_issue_number_text(
                            old
                        ) == normalize_issue_number_text(new)
                    except ValueError:
                        equal = False
                    if not equal:
                        raise ArchiveMetadataRenderError("issue_number_conflict")
                    continue
                if (
                    field == "credits"
                    and document == "ComicInfo"
                    and snapshot.values.credits is not None
                ):
                    if comicinfo_credits_match(
                        old,
                        snapshot.values.credits,
                        legacy_artist=archive.files.legacy_artist_projection,
                        unpaired=not archive.files.metroninfo.payload,
                    ):
                        continue
                    new = comicinfo_credits(snapshot.values.credits)
                elif field == "credits" and snapshot.values.credits is not None:
                    new = xml_credits(snapshot.values.credits)
                if field == "series_type":
                    old, new = (
                        _format_text(existing.series_type),
                        _format_text(snapshot.values.series_type),
                    )
                if field == "language":
                    new = archive_language_code(new) or new
                if (
                    field in {"title", "sort_title"}
                    and snapshot.entity_kind is MetadataEntityKind.SERIES
                    and isinstance(old, str)
                    and isinstance(new, str)
                    and (
                        old.strip() == new.strip()
                        or (field == "title" and series_title_matches(old, new, issue, archive))
                    )
                ):
                    # XML readers trim both names; punctuation changes need identity proof.
                    continue
                if old != new and not _authorized(
                    snapshot,
                    previous,
                    field,
                    old,
                    replace_managed,
                    comicinfo=document == "ComicInfo",
                ):
                    raise ArchiveMetadataRenderError("unreconciled_field", field)
    parts = archive.comicinfo.publication_date_parts
    current = issue.values.cover_date
    if (
        current is None
        and archive.comicinfo.issue.cover_date is None
        and not any(
            origin.field == "cover_date" and origin.user_override for origin in issue.origins
        )
    ):
        return
    if any(part is not None for part in parts):
        new_parts = (
            (current.year, current.month, current.day)
            if current is not None
            else (None, None, None)
        )
        if any(old is not None and old != new for old, new in zip(parts, new_parts, strict=True)):
            previous_date = previous_issue.values.cover_date if previous_issue is not None else None
            old_parts = (
                (previous_date.year, previous_date.month, previous_date.day)
                if previous_date is not None
                else (None, None, None)
            )
            if not _authorized(
                issue, previous_issue, "cover_date", previous_date, replace_managed
            ) or not (
                any(
                    origin.field == "cover_date" and origin.user_override
                    for origin in issue.origins
                )
                or all(
                    part is None or part == old for part, old in zip(parts, old_parts, strict=True)
                )
            ):
                raise ArchiveMetadataRenderError("unreconciled_field", "cover_date")


def _series_separator_key(value: str) -> str:
    value = re.sub(r"\s+[-\u2013\u2014]\s+", " : ", value)
    return " ".join(value.replace(":", " : ").split())


def series_title_variant(old: str, new: str) -> bool:
    """Only separators or a missing final stop in an initialism such as K.O."""
    return _series_separator_key(old) == _series_separator_key(new) or (
        new == old + "." and re.search(r"\b(?:[A-Z]\.)+[A-Z]$", old) is not None
    )


def import_title_label(old: str, new: str, publisher: str | None, kind: str | None) -> bool:
    """Check the label shape only. The registered import must prove the original title."""
    from pullbox.core.publisher_names import PublisherNames

    if kind == "volume" and old == f"{new} - Volume":
        return True
    prefix, separator, title = new.partition(": ")
    return bool(
        publisher
        and prefix
        and separator
        and title == old
        and PublisherNames().split(prefix) == (publisher, None)
    )


def series_title_matches(
    old: str, new: str, issue: MetadataSnapshot, archive: ArchiveMetadataReconciliation
) -> bool:
    if archive.files.verified_series_title == old and (
        series_title_variant(old, new)
        or old == f"{new} - Volume"
        or (
            archive.comicinfo.series.publisher
            and new == f"{archive.comicinfo.series.publisher}: {old}"
        )
    ):
        return True
    # Unmanaged operations still require the original exact issue anchor.
    return _series_separator_key(old).casefold() == _series_separator_key(new).casefold() and any(
        item.identity in issue.identities for item in archive.evidence
    )


def _render_core(
    series: MetadataSnapshot,
    issue: MetadataSnapshot,
    ci: ET.Element,
    mi: ET.Element,
    *,
    keep_stories: bool,
    keep_summary: bool = False,
) -> None:
    if not series.values.title or not series.values.title.strip():
        raise ArchiveMetadataRenderError("missing_series_title")
    parent = mi.find("Series")
    if parent is None:
        parent = ET.SubElement(mi, "Series")
    for field, (ci_tag, mi_tag) in _SERIES_PATHS.items():
        value = getattr(series.values, field)
        if field == "series_type":
            value = _format_text(series.values.series_type)
        if ci_tag is not None:
            set_text(ci, ci_tag, value)
        if field == "series_type" and series.values.series_type in _COMICINFO_ONLY_FORMATS:
            value = None
        if field == "year_start" and series.values.year_start is not None:
            value = f"{series.values.year_start:04d}"
        set_text(parent, mi_tag, None if field == "issue_count" and value == 0 else value)
    language = archive_language_code(series.values.language) or series.values.language
    set_text(ci, "LanguageISO", language)
    if language:
        parent.set("lang", language)
    else:
        parent.attrib.pop("lang", None)
    publisher = mi.find("Publisher")
    if (
        publisher is not None
        and "id" in publisher.attrib
        and publisher.findtext("Name") != series.values.publisher
    ):
        raise ArchiveMetadataRenderError("resource_metadata_change", "publisher")
    if series.values.publisher:
        if publisher is None:
            publisher = ET.SubElement(mi, "Publisher")
        set_text(publisher, "Name", series.values.publisher)
    elif publisher is not None:
        if publisher.attrib or publisher.find("Imprint") is not None:
            raise ArchiveMetadataRenderError("unsupported_content", "Publisher")
        mi.remove(publisher)
    set_text(ci, "Publisher", series.values.publisher)
    for field, (ci_tag, mi_tag) in _ISSUE_PATHS.items():
        if keep_summary and field == "description":
            continue
        value = getattr(issue.values, field)
        if ci_tag is not None:
            set_text(ci, ci_tag, value)
        set_text(mi, mi_tag, value)
    cover = issue.values.cover_date
    set_text(mi, "CoverDate", cover)
    if (
        cover is not None
        or all(ci.findtext(tag) for tag in ("Year", "Month", "Day"))
        or any(origin.field == "cover_date" and origin.user_override for origin in issue.origins)
    ):
        for tag, value in zip(
            ("Year", "Month", "Day"),
            (cover.year, cover.month, cover.day) if cover else (None, None, None),
            strict=True,
        ):
            set_text(ci, tag, value)
    title = issue.values.title
    set_text(ci, "Title", title)
    stories = mi.find("Stories")
    if keep_stories:
        return
    if title:
        if stories is None:
            stories = ET.SubElement(mi, "Stories")
        set_text(stories, "Story", title)
    elif stories is not None:
        _assert_container_replaceable(stories, "title")
        mi.remove(stories)


def _render_ids(
    series: MetadataSnapshot,
    issue_ids: tuple[ExternalIdentityRef, ...],
    ci: ET.Element,
    mi: ET.Element,
    primary: ExternalIdentityRef | None,
) -> None:
    ids = mi.find("IDS")
    if ids is None and issue_ids:
        ids = ET.SubElement(mi, "IDS")
    if ids is not None:
        for child in ids:
            if child.get("source", "").casefold() in {"league of comic geeks", "locg"}:
                child.set("source", "League of Comic Geeks")
                if primary is not None:
                    child.attrib.pop("primary", None)
        for identity in sorted(issue_ids, key=lambda item: (item.namespace, item.external_id)):
            nodes = [
                node
                for node in ids.findall("ID")
                if node.get("source") == _SOURCES[identity.namespace]
            ]
            if not nodes:
                nodes = [ET.SubElement(ids, "ID", {"source": _SOURCES[identity.namespace]})]
            for child in nodes:
                child.text = identity.external_id
                child.attrib.pop("primary", None)
            if identity == primary:
                nodes[0].set("primary", "true")
    parent = mi.find("Series")
    assert parent is not None
    if primary is not None:
        parent.attrib.pop("id", None)
        for identity in series.identities:
            if identity.namespace == primary.namespace:
                parent.set("id", identity.external_id)
    notes = with_note_markers(ci.findtext("Notes") or "", comicvine_note_markers(series, issue_ids))
    if notes:
        set_text(ci, "Notes", notes)


def comicvine_note_markers(
    series: MetadataSnapshot, issue_ids: tuple[ExternalIdentityRef, ...]
) -> tuple[str, ...]:
    markers = []
    for identities, marker in ((series.identities, "cv_vol_id"), (issue_ids, "cv_issue_id")):
        for identity in identities:
            if identity.namespace is IdentityNamespace.COMICVINE:
                markers.append(f"[{marker}:{identity.external_id}]")
    return tuple(markers)


def render_issue_pages(ci: ET.Element, mi: ET.Element, issue: MetadataSnapshot) -> None:
    for page in issue.reference_pages:
        if (
            not any(
                i.namespace == page.namespace and i.external_id == page.external_id
                for i in issue.identities
            )
            or page.page(page.namespace, page.external_id, page.url) != page.url
        ):
            raise ArchiveMetadataRenderError("unverified_identity", "Web")
    try:
        project_issue_pages(ci, mi, issue.reference_pages)
    except ValueError as exc:
        raise ArchiveMetadataRenderError("label_override_changed", "Web") from exc


def _render_credits(
    issue: MetadataSnapshot,
    archive: ArchiveMetadataReconciliation,
    ci: ET.Element,
    mi: ET.Element,
    *,
    reviewed: bool,
) -> None:
    credits = issue.values.credits
    if credits is None:
        if any(origin.field == "credits" and origin.user_override for origin in issue.origins):
            existing = mi.find("Credits")
            if existing is not None:
                _assert_container_replaceable(existing, "credits")
                mi.remove(existing)
            for tag in COMICINFO_ROLES:
                set_text(ci, tag, None)
        return
    billed = archive.comicinfo.issue.credits
    if archive.files.legacy_artist_projection:
        if not archive.files.metroninfo.payload and billed == cover_import_credits(
            credits, original=True, existing=billed
        ):
            corrected = cover_import_credits(credits, original=False)
            for tag in ("Penciller", "Translator"):
                role = COMICINFO_ROLES[tag]
                names = [c.name for c in corrected if role in c.role.split(", ")]
                if names:
                    set_text(ci, tag, ", ".join(names))
    else:
        projected = comicinfo_credits(credits, existing=billed)
        for tag, role in COMICINFO_ROLES.items():
            if not projected and tag == "Writer":
                # Retain the empty credit marker in place across verification renders.
                writer = ci.find(tag)
                if writer is not None and not writer.text and not writer.attrib and not len(writer):
                    continue
            names = [credit.name for credit in projected if role in credit.role.split(", ")]
            # Canonical credits sort by name. Keep the comic's billing order and
            # spacing only when every complete name occurs in the same role.
            billing = ci.findtext(tag)
            if (
                billing
                and names
                and names == [c.name for c in billed or () if role in c.role.split(", ")]
                and billing.count(",") == ", ".join(names).count(",")
            ):
                continue
            distinct = (
                distinct_penciller_billing(billing, names)
                if billing and tag == "Penciller"
                else None
            )
            set_text(ci, tag, distinct or ", ".join(names))
        if not projected and ci.find("Writer") is None:
            ET.SubElement(ci, "Writer")
    credits = xml_credits(credits)
    previous = archive.metroninfo.issue.credits
    if previous == credits:
        return
    existing = mi.find("Credits")
    if (
        reviewed
        and existing is not None
        and previous
        and any("id" in node.attrib for node in existing.iter())
        and set(previous) < set(credits)
    ):
        # Append without assigning any old ID to a reconstructed creator or role.
        # Canonical credits group identical names; don't rely on that grouping
        # when the file has distinct entries that could refer to different people.
        if len(previous) != len(existing.findall("Credit")) or len(
            {credit.name.casefold() for credit in credits}
        ) != len(credits):
            raise ArchiveMetadataRenderError("resource_metadata_change", "credits")
        retained = set(previous)
        credits = tuple(credit for credit in credits if credit not in retained)
        parent = existing
    else:
        if existing is not None:
            _assert_container_replaceable(existing, "credits")
            mi.remove(existing)
        parent = ET.SubElement(mi, "Credits")
    for credit in credits:
        node = ET.SubElement(parent, "Credit")
        ET.SubElement(node, "Creator").text = credit.name
        if credit.role:
            roles = ET.SubElement(node, "Roles")
            for role in credit.role.split(", "):
                label = role.title()
                if label not in metron_credit_roles():
                    raise ArchiveMetadataRenderError("invalid_output", "credits")
                ET.SubElement(roles, "Role").text = label


def _assert_container_replaceable(node: ET.Element, field: str) -> None:
    if any("id" in child.attrib for child in node.iter()):
        raise ArchiveMetadataRenderError("resource_metadata_change", field)
    if any(not isinstance(child.tag, str) for child in node.iter()):
        raise ArchiveMetadataRenderError("unsupported_content", field)


def project_file_pages(ci: ET.Element, mi: ET.Element, pages: int | None) -> bool:
    """Project only the verified reader length. Return whether ComicInfo changed."""
    if pages is None or pages <= 0:
        return False
    changed = ci.findtext("PageCount") != str(pages)
    if changed:
        set_text(ci, "PageCount", pages)
    if mi.findtext("PageCount") != str(pages):
        set_text(mi, "PageCount", pages)
    return changed


def _validated_pair(
    ci: ET.Element,
    mi: ET.Element,
    *,
    story_baseline: MetadataSnapshot | None = None,
    legacy_artist_projection: bool = False,
    verified_collection: bool = False,
    original_comicinfo: bytes | None = None,
    reviewed_summary: str | None = None,
    preserved_summaries: tuple[str | None, str | None] | None = None,
) -> RenderedArchiveMetadata:
    result = RenderedArchiveMetadata(
        original_comicinfo
        if original_comicinfo is not None
        else ET.tostring(ci, encoding="utf-8", xml_declaration=True),
        ET.tostring(mi, encoding="utf-8", xml_declaration=True),
    )
    try:
        parse_metadata_xml(result.comicinfo, root_name="ComicInfo")
        validate_metroninfo_xml(result.metroninfo)
    except MetadataXmlError as exc:
        raise ArchiveMetadataRenderError("invalid_output") from exc
    check = reconcile_archive_metadata(
        ArchiveMetadataFiles(
            MetadataFile("ComicInfo.xml", 1, result.comicinfo),
            MetadataFile("MetronInfo.xml", 1, result.metroninfo),
            legacy_artist_projection=legacy_artist_projection,
            verified_collection=verified_collection,
        ),
        story_baseline=story_baseline,
    )
    if reviewed_summary is not None:
        # XML readers normalize line endings and trim outer space, not paragraph breaks.
        expected = reviewed_summary.replace("\r\n", "\n").replace("\r", "\n").strip() or None
        if any(doc.issue.description != expected for doc in (check.comicinfo, check.metroninfo)):
            raise ArchiveMetadataRenderError("output_disagreement", "Summary")
    differences = check.differences
    if preserved_summaries is not None:
        # Only this exact pair may remain different. Never waive another disagreement.
        if preserved_summaries != (ci.findtext("Summary"), mi.findtext("Summary")):
            raise ArchiveMetadataRenderError("output_disagreement", "Summary")
        differences = tuple(
            d for d in differences if (d.entity, d.field) != ("issue", "description")
        )
    if (
        differences
        or check.identity_conflicts
        or any(item.code != "unmapped_content" for item in check.diagnostics)
    ):
        locator = next(
            (item.locator for item in check.diagnostics if item.code != "unmapped_content"),
            differences[0].field if differences else "",
        )
        raise ArchiveMetadataRenderError("output_disagreement", locator)
    return result
