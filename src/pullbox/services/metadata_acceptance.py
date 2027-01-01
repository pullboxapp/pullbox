"""Field decisions only. No provider I/O, link changes, catalog expansion or jobs."""

from collections.abc import Iterable
from enum import StrEnum

from pullbox.core.featured_names import APPEARANCE_GROUP
from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.schemas.metadata_sources import SourceStatus
from pullbox.services.metadata_assembly import missing_metadata_value
from pullbox.services.metadata_editions import EDITION_FIELDS
from pullbox.services.metadata_publication_refresh import ISSUE_PUBLICATION, SERIES_PUBLICATION
from pullbox.services.metadata_series_refresh_state import (
    ISSUE_FIELDS,
    SERIES_FIELDS,
    RefreshEntityState,
)

# These are the scopes of existing confirmations, not an invitation to expand them
# when another field becomes available to full refresh.
SERIES_LABELS = {
    "sort_title": "Sort title",
    "genres": "Genres",
    "keywords": "Keywords",
    "archive_format": "Publication format",
    "description": "Description",
    "publisher": "Publisher",
    "year_start": "Start year",
    "year_end": "End year",
    "volume": "Volume",
    "language": "Language",
}
ISSUE_LABELS = {
    "title": "Title",
    "description": "Summary",
    "cover_date": "Cover date",
    "store_date": "Store date",
    "page_count": "Catalog page count",
    "credits": "Creator credits",
    "content_rating": "Content rating",
}
ISSUE_WITH_APPEARANCES = {**ISSUE_LABELS, **{key: key.capitalize() for key in APPEARANCE_GROUP}}

SERIES_DESCRIPTIVE = frozenset(SERIES_LABELS) | SERIES_PUBLICATION | {"title"}
ISSUE_DESCRIPTIVE = frozenset(ISSUE_WITH_APPEARANCES) | ISSUE_PUBLICATION
SERIES_SUPPLEMENTAL = frozenset({"archive_format"})
ISSUE_SUPPLEMENTAL = frozenset({"story_titles", "foc_date", "community_rating"})
# Catalog identity, lifecycle and artwork are inputs only for existing interactive
# refresh operations. Edition facts require independent printing verification.
SERIES_REFRESH = (SERIES_DESCRIPTIVE - SERIES_SUPPLEMENTAL) | SERIES_FIELDS
ISSUE_REFRESH = ISSUE_DESCRIPTIVE | ISSUE_FIELDS


class Decision(StrEnum):
    PROPOSED = "proposed"
    UNCHANGED = "unchanged"
    NEEDS_RETRIEVAL = "needs_retrieval"
    UNAVAILABLE = "unavailable"
    UNLINKED = "unlinked"
    CONFLICT = "conflict"


def source_decision(status: SourceStatus) -> Decision:
    if status in {SourceStatus.EMPTY, SourceStatus.NOT_FOUND, SourceStatus.NOT_QUERIED}:
        return Decision.NEEDS_RETRIEVAL
    if status in {SourceStatus.OK, SourceStatus.NOT_MODIFIED}:
        return Decision.UNCHANGED
    if status == SourceStatus.INCOMPATIBLE_RESPONSE:
        return Decision.CONFLICT
    return Decision.UNAVAILABLE


def missing_fields(
    record: RefreshEntityState, fields: Iterable[str], *, classified: bool
) -> frozenset[str]:
    # An origin on a blank field can represent a deliberate clear even when unlocked.
    reserved = {o.field for o in record.baseline.origins} if record.baseline else set()
    # A classification can be saved independently of its display label.
    if classified:
        reserved.add("content_rating")
    return frozenset(
        key
        for key in fields
        if key not in reserved
        and key not in record.overrides
        and missing_metadata_value(getattr(record.values, key))
        and (not record.baseline or getattr(record.baseline.values, key) is None)
    )


def accepted_fields(
    record: RefreshEntityState,
    snapshot: MetadataSnapshot,
    *,
    selected: frozenset[str] | None = None,
    missing_only: bool = False,
    classified: bool = False,
) -> frozenset[str]:
    """Return changed library fields, not provenance-only changes or unrelated operations."""
    if snapshot.entity_kind is MetadataEntityKind.ISSUE:
        fields = ISSUE_DESCRIPTIVE | ISSUE_SUPPLEMENTAL | EDITION_FIELDS
    elif snapshot.entity_kind is MetadataEntityKind.SERIES:
        fields = SERIES_DESCRIPTIVE
    else:
        raise ValueError("Choose a series or issue.")
    if selected is not None:
        fields = fields & selected
    fields = fields - record.overrides
    if record.baseline:
        fields = fields.difference(o.field for o in record.baseline.origins if o.user_override)
    if missing_only:
        fields = missing_fields(record, fields, classified=classified)
    return frozenset(
        key
        for key in fields
        if getattr(record.values, key) != getattr(snapshot.values, key)
        and not missing_metadata_value(getattr(snapshot.values, key))
    )


def project_missing(
    record: RefreshEntityState,
    proposed: MetadataSnapshot,
    keys: frozenset[str],
    *,
    classified: bool = False,
) -> MetadataSnapshot:
    return project_fields(record, proposed, keys, missing_only=True, classified=classified)


def project_fields(
    record: RefreshEntityState,
    proposed: MetadataSnapshot,
    keys: frozenset[str],
    *,
    missing_only: bool,
    classified: bool,
) -> MetadataSnapshot:
    """Only reviewed fields cross the write boundary, not new identities or artwork."""
    if keys != accepted_fields(
        record, proposed, selected=keys, missing_only=missing_only, classified=classified
    ):
        raise ValueError(
            "The selected metadata is no longer missing."
            if missing_only
            else "The metadata changed."
        )
    old = record.baseline
    values = old.values if old else record.values
    origins = tuple(o for o in old.origins if o.field not in keys) if old else ()
    observed = old.observed_identities if old else ()
    verified = {ref.namespace for ref in record.identities}
    return MetadataSnapshot(
        entity_kind=proposed.entity_kind,
        identities=record.identities,
        values=values.model_copy(update={key: getattr(proposed.values, key) for key in keys}),
        origins=origins + tuple(o for o in proposed.origins if o.field in keys),
        observed_identities=tuple(ref for ref in observed if ref.namespace not in verified),
        reference_pages=old.reference_pages if old else (),
        primary_provider=old.primary_provider if old else None,
        diagnostics=old.diagnostics if old else (),
    )
