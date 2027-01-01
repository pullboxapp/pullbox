"""Project the same local values, provenance and decisions used by the editors."""

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.core.metadata_plain_text import plain_description
from pullbox.models import Issue, Series, StoryArc
from pullbox.models.library import LibraryFile
from pullbox.models.story_arc import StoryArcLifecycle
from pullbox.schemas.api_catalog import (
    ArcDetail,
    ArcMetadata,
    FileSummary,
    IssueDetail,
    IssueMetadata,
    SeriesDetail,
    SeriesMetadata,
)
from pullbox.schemas.series_metadata_editor import SeriesMetadataEditorReview
from pullbox.services.api_catalog import arc_summaries, issue_summaries, series_summaries
from pullbox.services.arc_inheritance import inherited_arcs
from pullbox.services.issue_inheritance import issue_defaults
from pullbox.services.issue_library_editor import issue_editor_state, library_read
from pullbox.services.metadata_baselines import load_metadata_baseline
from pullbox.services.metadata_editor_origins import accepted_label
from pullbox.services.publication_classification import classification
from pullbox.services.series_metadata_editor import prepare_series_editor
from pullbox.services.story_arc_metadata_editor import arc_metadata_editor


def _public_name(field: str) -> str:
    return "catalog_page_count" if field == "page_count" else field


async def series_detail(db: AsyncSession, row: Series) -> SeriesDetail:
    prepared = await prepare_series_editor(
        db, row.id, SeriesMetadataEditorReview(mode="library_only")
    )
    state = prepared.state
    values = state.series.values
    (summary,) = await series_summaries(db, [row])
    fields = {
        f.key.removeprefix("series."): f
        for f in prepared.preview.editor_fields
        if f.key.startswith("series.")
    }
    metadata = SeriesMetadata.model_validate(values, from_attributes=True)
    metadata.description = plain_description(state.series.baseline, values.description)
    metadata.imprint = state.series_imprint or values.imprint
    for name in ("country", "language"):
        setattr(metadata, name, fields[name].current or None)
    return SeriesDetail(
        **summary.model_dump(),
        metadata=metadata,
        revision=prepared.preview.library_key,
        publication=await classification(db, row, editor=True),
        source_labels={
            name: f.current_source_label for name, f in fields.items() if f.current_source_label
        },
        protected_fields=[name for name, f in fields.items() if f.overridden],
    )


async def issue_detail(db: AsyncSession, row: Issue) -> IssueDetail:
    state = await issue_editor_state(db, row.id)
    member = state.issues[0]
    series = await db.get(Series, row.series_id)
    assert series is not None
    publication = await classification(db, series, row.id, editor=True, issue_type=row.issue_type)
    editor = library_read(state, publication)
    inherited = issue_defaults(state, publication)
    metadata = IssueMetadata.model_validate(member.values, from_attributes=True)
    metadata.description = plain_description(member.baseline, member.values.description)
    # Keep arrays and numerical values typed. The editor's display strings are not a wire format.
    scopes: dict[str, str] = {field: default.scope for field, default in inherited.items()}
    for field, default in inherited.items():
        if field in ("genres", "keywords"):
            setattr(metadata, field, tuple(default.value.splitlines()))
        elif field in IssueMetadata.model_fields:
            setattr(metadata, field, default.value)
    for field in (
        "cover_type",
        "interior_color",
        "paper_stock",
        "dimensions",
        "publication_frequency",
    ):
        if field not in inherited:
            setattr(metadata, field, editor.values[field] or None)
    if arcs := inherited_arcs(member):
        metadata.story_arcs = arcs
        scopes["story_arcs"] = "memberships"
    files = await db.scalars(
        select(LibraryFile)
        .options(
            load_only(
                LibraryFile.id,
                LibraryFile.file_format,
                LibraryFile.storage_mode,
                LibraryFile.page_count,
            )
        )
        .where(or_(LibraryFile.issue_id == row.id, LibraryFile.copy_issue_id == row.id))
        .order_by(LibraryFile.id)
    )
    (summary,) = await issue_summaries(db, [row])
    return IssueDetail(
        **summary.model_dump(),
        metadata=metadata,
        publication=publication,
        revision=editor.revision,
        provider_links=editor.provider_links,
        protected_fields=[_public_name(field) for field in editor.protected_fields],
        source_labels={_public_name(k): v for k, v in editor.source_labels.items() if v != "None"},
        inherited_fields=scopes,
        memberships=member.tracked_chapters,
        files=[FileSummary.model_validate(file) for file in files],
    )


async def arc_detail(db: AsyncSession, row: StoryArc) -> ArcDetail:
    (summary,) = await arc_summaries(db, [row])
    if row.lifecycle == StoryArcLifecycle.ACTIVE:
        editor = await arc_metadata_editor(db, row.id)
        locked, protected, sources = (
            editor.title_locked,
            editor.protected_fields,
            editor.source_labels,
        )
    else:
        # Archived arcs are still readable, but cannot enter the active editor.
        saved = await load_metadata_baseline(db, MetadataEntityKind.STORY_ARC, row.id)
        origins = saved.snapshot.origins if saved else ()
        locked = True
        protected = [origin.field for origin in origins if origin.user_override]
        sources = {origin.field: accepted_label(origin) for origin in origins}
    return ArcDetail(
        **summary.model_dump(),
        revision=str(row.revision),
        title_locked=locked,
        protected_fields=protected,
        source_labels=sources,
        metadata=ArcMetadata.model_validate(row),
    )
