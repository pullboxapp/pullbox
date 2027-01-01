"""Capture selected canonical series values without refreshing issue metadata."""

import hashlib
import json

from pydantic import TypeAdapter

from pullbox.core.archive_metadata import ArchiveMetadataFiles
from pullbox.core.archive_metadata_fields import archive_issue_identities, xml_credits
from pullbox.core.featured_names import APPEARANCE_GROUP
from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.schemas.issue_file_metadata import FileMetadataChange, FileMetadataPreview
from pullbox.schemas.metadata_issue_arcs import ArcProjection
from pullbox.schemas.metadata_labels import MANAGED_LIST_FIELDS, GenreProjection
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.services.archive_metadata_binding import ArchiveMetadataTarget
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.services.archive_metadata_rendering import (
    _SOURCES,
    ArchiveMetadataRenderError,
    render_archive_metadata,
)
from pullbox.services.issue_file_metadata import (
    PreparedFileMetadata,
    _fields,
    equivalent_comicinfo_alias_changes,
    equivalent_format_change,
    verified_reference_fields,
)
from pullbox.services.issue_file_metadata_review import (
    comicinfo_credit_additions,
    has_unconfirmed_billing,
    identified_comicinfo,
)
from pullbox.services.metadata_gap_sync import (
    has_embedded_gap,
    has_library_gap,
    identified_gap_pair,
)
from pullbox.services.metadata_series_refresh_state import RefreshEntityState
from pullbox.services.series_metadata_propagation_rendering import REFRESH_FIELDS, REPLACEMENTS


def stable_propagation_evidence(value: RefreshEntityState | ArchiveMetadataTarget) -> bytes:
    data = TypeAdapter(type(value)).dump_python(value, mode="json")
    if isinstance(value, ArchiveMetadataTarget):
        if not value.binding.verified_collection:
            data["binding"].pop("verified_collection", None)
        metadata = data["binding"]["metadata"]
        entities = [metadata["series"], *metadata["issues"]]
    else:
        entities = [data]
    # Sets have no semantic order; Python changes their iteration order on restart.
    for entity in entities:
        entity["overrides"] = sorted(entity["overrides"])
        if not entity.get("story_genres"):
            entity.pop("story_genres", None)
        if not entity.get("tracked_chapters"):
            entity.pop("tracked_chapters", None)
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def canonical_snapshot(state: RefreshEntityState, kind: MetadataEntityKind) -> MetadataSnapshot:
    from pullbox.services.issue_reference_pages import with_reference_pages

    snapshot = MetadataSnapshot(
        entity_kind=kind,
        primary_provider=state.baseline.primary_provider if state.baseline else None,
        identities=state.identities,
        values=state.values,
        origins=state.baseline.origins if state.baseline else (),
    )
    return with_reference_pages(state, snapshot)


def _check_prior_links(
    issue: MetadataSnapshot,
    fields: frozenset[str],
    old: dict[str, str],
    files: ArchiveMetadataFiles,
) -> bool:
    """Route a pending backfill to paired review, never grant ID writes to a projection."""
    ids = archive_issue_identities(issue.identities)
    if len(ids) < 2:
        return False
    linked = {(_SOURCES[ref.namespace], ref.external_id) for ref in ids}
    present = {
        (old.get(path + "/@source"), value)
        for path, value in old.items()
        if path.startswith("MetronInfo/IDS[1]/ID[") and path.endswith("]")
    }
    if not linked.intersection(present) or linked <= present:
        return False
    if any(REPLACEMENTS[key] in fields for key in APPEARANCE_GROUP):
        return True
    if not issue.values.credits or not any(k.startswith("MetronInfo/Credits[") for k in old):
        return False
    archive = reconcile_archive_metadata(files, story_baseline=issue)
    return xml_credits(issue.values.credits) != archive.metroninfo.issue.credits


def prepare_projection(
    target: ArchiveMetadataTarget,
    files: ArchiveMetadataFiles,
    fields: frozenset[str],
    genre_projection: GenreProjection | None = None,
    arc_projection: ArcProjection | None = None,
) -> PreparedFileMetadata:
    bound = target.binding.file_metadata
    protected = (
        fields
        - {
            "title",
            "sort_title",
            "year_start",
            "volume",
            "volume_count",
            "format",
            "publication_titles",
            "content_rating",
            "genres",
            "story_arcs",
            *MANAGED_LIST_FIELDS,
        }
    ) | ({"series_type", "archive_format"} if "format" in fields else set())
    origins = bound.issues[0].baseline.origins if bound.issues[0].baseline else ()
    if protected & (bound.issues[0].overrides | {o.field for o in origins if o.user_override}):
        raise ArchiveMetadataRenderError("propagation_issue_override")
    baseline = bound.series.baseline
    if baseline is not None:
        for origin in baseline.origins:
            if (
                origin.user_override
                and origin.field in fields
                and origin.field in {"publisher", "year_start"}
                and getattr(baseline.values, origin.field) is not None
                and getattr(bound.series.values, origin.field) is None
            ):
                # These two fields come from live library columns. A formerly
                # pinned value disappearing is not a saved manual clear.
                raise ArchiveMetadataRenderError("propagation_library_value_lost", origin.field)
    series = canonical_snapshot(bound.series, MetadataEntityKind.SERIES)
    issue = canonical_snapshot(bound.issues[0], MetadataEntityKind.ISSUE)
    if fields >= REFRESH_FIELDS and files.verified_collection and not issue.values.title:
        from pullbox.services.archive_metadata_preservation import preserved_roots
        from pullbox.services.collection_titles import with_collection_title

        archive = reconcile_archive_metadata(files, story_baseline=issue)
        if (
            with_collection_title(archive, bound.issues[0], preserved_roots(files)[1])
            is not archive
        ):
            # A library gap needs issue-level provenance, not a series-only projection.
            raise ArchiveMetadataRenderError("propagation_pair_required")
    pair = render_archive_metadata(
        series,
        issue,
        files,
        propagation_fields=fields,
        genre_projection=genre_projection,
        arc_projection=arc_projection,
    )
    changes: list[FileMetadataChange] = []
    aliases: frozenset[str] = frozenset()
    formats = {}
    existing: set[str] = set()
    check_prior_links = False
    for name, original, rendered in (
        ("ComicInfo.xml", files.comicinfo.payload, pair.comicinfo),
        ("MetronInfo.xml", files.metroninfo.payload, pair.metroninfo),
    ):
        old, new = _fields(original), _fields(rendered)
        existing.update(old)
        if name == "ComicInfo.xml":
            aliases = equivalent_comicinfo_alias_changes(old, new)
        elif fields >= REFRESH_FIELDS:
            if issue.values.credits and not any(
                path.startswith("MetronInfo/Credits[") for path in old
            ):
                # A valid pair can still have credits only in ComicInfo. Use the
                # normal issue review gates, never extend a series-only edit.
                archive = reconcile_archive_metadata(files, story_baseline=issue)
                if comicinfo_credit_additions(bound, archive, issue) or has_unconfirmed_billing(
                    bound, archive, issue
                ):
                    raise ArchiveMetadataRenderError("propagation_pair_required")
            check_prior_links = _check_prior_links(issue, fields, old, files)
        key = "ComicInfo/Format[1]" if name == "ComicInfo.xml" else "MetronInfo/Series[1]/Format[1]"
        formats[name] = old.get(key)
        changes.extend(
            FileMetadataChange(document=name, field=key, before=old.get(key), after=new.get(key))
            for key in sorted(old.keys() | new.keys())
            if old.get(key) != new.get(key)
        )
    incoming = has_embedded_gap(bound.issues[0], existing)
    if fields >= REFRESH_FIELDS and (incoming or has_library_gap(bound, existing)):
        archive = reconcile_archive_metadata(files, story_baseline=issue)
        if identified_gap_pair(bound, archive) or (
            incoming and identified_comicinfo(bound, archive, issue)
        ):
            raise ArchiveMetadataRenderError("propagation_pair_required")
    evidence = stable_propagation_evidence(target)
    evidence += json.dumps(sorted(fields)).encode()
    key = hashlib.sha256(evidence + pair.comicinfo + pair.metroninfo).hexdigest()
    return PreparedFileMetadata(
        target,
        series,
        issue,
        None,
        FileMetadataPreview(
            file_id=target.binding.library_file_id,
            file_name=target.path.name,
            file_page_count=files.file_page_count,
            changes=changes,
            review_key=key,
            unchanged=not changes,
        ),
        equivalent_alias_changes=aliases,
        check_prior_links=check_prior_links,
        verified_reference_fields=verified_reference_fields(files, issue, pair),
        equivalent_format_change=equivalent_format_change(
            bound, formats["ComicInfo.xml"], formats["MetronInfo.xml"]
        ),
    )
