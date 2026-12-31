"""Single-issue library edits. Never open, move or write an archive here."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError
from pullbox.core.issue_barcodes import barcode_gtin, native_kind
from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.core.metadata_plain_text import plain_description
from pullbox.core.publication import (
    ISSUE_PUBLICATION_OPTIONS,
    PUBLICATION_FIELDS,
    normalize,
    publication_choice,
    publication_label,
)
from pullbox.core.publication_colors import (
    COLOR_OPTIONS,
    FLAG_COLORS,
    comicinfo_flag,
    interior_color,
)
from pullbox.core.publication_dimensions import NAMED_SIZES, normalize_dimensions
from pullbox.core.publication_frequency import FREQUENCY_OPTIONS, normalize_frequency
from pullbox.core.publication_stock import STOCK_OPTIONS, stock_choice
from pullbox.models import Issue, Series
from pullbox.schemas.issue_metadata_editor import (
    ISSUE_EDITOR_FIELDS,
    STRUCTURED_ISSUE_FIELDS,
    IssueLibraryRead,
    IssueMetadataEditorReview,
    IssueNumberConflict,
    IssueNumberResolution,
)
from pullbox.schemas.metadata_snapshot import (
    MetadataSnapshot,
    MetadataValues,
)
from pullbox.schemas.publication import PublicationRead
from pullbox.services import issue_character_editor, issue_credit_editor, issue_subject_editor
from pullbox.services.arc_inheritance import inherited_arcs
from pullbox.services.issue_inheritance import issue_defaults
from pullbox.services.issue_metadata_editor import (
    apply_library_field,
    display_editor_value,
    edited_content_rating,
    issue_library_revision,
    structured_rows,
)
from pullbox.services.issue_number_consolidation import can_transfer, consolidate, pending
from pullbox.services.issue_reference_pages import with_reference_pages
from pullbox.services.metadata_assembly import assemble_metadata
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_editor_origins import publication_source, saved_field_sources
from pullbox.services.metadata_entity_values import apply_issue_metadata_values
from pullbox.services.metadata_issue_ratings import accepted_rating
from pullbox.services.metadata_series_refresh_state import (
    SeriesRefreshState,
    read_series_refresh_state,
)
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.publication_classification import classification
from pullbox.services.summary_sync import summary_legacy_number


async def issue_editor_state(
    session: AsyncSession, issue_id: int, *, lock: bool = False
) -> SeriesRefreshState:
    series_id = await session.scalar(select(Issue.series_id).where(Issue.id == issue_id))
    if series_id is None:
        raise NotFoundError("Issue", issue_id)
    if lock:
        await session.execute(select(Series.id).where(Series.id == series_id).with_for_update())
        await session.execute(select(Issue.id).where(Issue.id == issue_id).with_for_update())
    return await read_series_refresh_state(session, series_id, issue_ids=(issue_id,))


def _snapshot(state: SeriesRefreshState) -> MetadataSnapshot:
    member = state.issues[0]
    return assemble_metadata(
        MetadataEntityKind.ISSUE,
        member.identities,
        (),
        state.policies,
        now=datetime.now(UTC),
        current=member.values,
        previous=member.baseline,
        overrides=member.overrides,
        parent_identities=state.series.identities,
    )


async def read_issue_library(session: AsyncSession, issue_id: int) -> IssueLibraryRead:
    state = await issue_editor_state(session, issue_id)
    result = library_read(state, await _publication(session, state))
    result.creator_options = await issue_credit_editor.options(session, issue_id)
    result.character_options = await issue_character_editor.options(session, issue_id)
    result.subject_options = await issue_subject_editor.options(session, state)
    return result


async def _publication(session: AsyncSession, state: SeriesRefreshState) -> PublicationRead:
    series = await session.get(Series, state.series.local_id)
    assert series is not None
    issue = state.issues[0]
    return await classification(
        session, series, issue.local_id, editor=True, issue_type=issue.issue_type
    )


async def publication_for_locks(
    session: AsyncSession, state: SeriesRefreshState, review: IssueMetadataEditorReview
) -> PublicationRead | None:
    # Resolve the same verified projection the editor displayed, not a presumed
    # format from the filename or the old issue type. No provider requests.
    if any(
        key in PUBLICATION_FIELDS and (edit.source in {"library", "reset"} or edit.pin_inherited)
        for key, edit in review.edits.items()
    ):
        return await _publication(session, state)
    return None


def library_read(
    state: SeriesRefreshState, publication: PublicationRead | None = None
) -> IssueLibraryRead:
    member = state.issues[0]
    snapshot = with_reference_pages(member, _snapshot(state))
    sources = saved_field_sources(member)
    locked = [
        o.field for o in snapshot.origins if o.user_override and o.field in ISSUE_EDITOR_FIELDS
    ]
    values = {
        field: display_editor_value(getattr(member.values, field)) for field in ISSUE_EDITOR_FIELDS
    }
    values["description"] = plain_description(member.baseline, member.values.description) or ""
    arcs = inherited_arcs(member)
    if arcs:
        values["story_arcs"] = display_editor_value(arcs)
        sources["story_arcs"] = "Tracked story arcs"
    values["interior_color"] = (
        interior_color(member.values.interior_color, member.values.black_and_white) or ""
    )
    if "black_and_white" in locked and "interior_color" not in locked:
        locked.append("interior_color")
    if "black_and_white" in sources:
        sources["interior_color"] = sources["black_and_white"]
    rating = member.values.content_rating
    score = accepted_rating(member.baseline)
    inherited = issue_defaults(state, publication)
    options = {**ISSUE_PUBLICATION_OPTIONS, **COLOR_OPTIONS, **STOCK_OPTIONS}
    codes = {key: entry.value for key, entry in inherited.items() if key in options}
    defaults = {
        key: options[key][entry.value] if key in codes else entry.value
        for key, entry in inherited.items()
    }
    options["publication_frequency"] = {name: name for name in FREQUENCY_OPTIONS}
    values["publication_frequency"] = normalize_frequency(values["publication_frequency"])
    options["dimensions"] = {name: name for name in NAMED_SIZES}
    values["dimensions"] = normalize_dimensions(member.values.dimensions) or values["dimensions"]
    if size := defaults.get("dimensions"):
        options["dimensions"][size] = size
    cover_build = normalize(construction=member.values.cover_type).construction
    if cover_build:
        values["cover_type"] = ""
    for key in STOCK_OPTIONS:
        if raw := values[key]:
            values[key] = stock_choice(key, raw) or raw
            if values[key] not in options[key]:
                # Keep an unrecognized saved description on this issue only.
                options[key] = {**options[key], raw: raw}
    notes: dict[str, str] = {}
    if member.legacy_rating_protected:
        notes["content_rating"] = member.file_rating_notice
    if publication:
        values["volume_number"] = publication_choice(publication, "volume_number") or ""
        if source := publication_source(publication, "volume_number"):
            sources.setdefault("volume_number", source)
        for key in ISSUE_PUBLICATION_OPTIONS:
            fact = PUBLICATION_FIELDS[key]
            value = publication_choice(publication, key)
            if fact in publication.conflicts and not value and key not in locked:
                notes[key] = (
                    "Series providers disagree. Choose a value for this issue or leave it unset."
                )
            if key == "distribution" and len(publication.distribution) > 1:
                names = ", ".join(publication_label(item) for item in publication.distribution)
                if fact in publication.inherited:
                    defaults[key] = names
                notes[key] = f"Current distribution: {names}. Choosing one overrides this list."
            if key == "publication_edition" and len(publication.edition_types) > 1:
                notes[key] = (
                    "Current editions: "
                    + ", ".join(publication_label(item) for item in publication.edition_types)
                    + ". Choosing one overrides this list."
                )
            if fact in publication.inherited:
                continue
            values[key] = value or ""
            if label := publication_source(publication, key):
                sources.setdefault(key, label)
            if key not in {"publication_binding", "construction"}:
                continue
            legacy = "cover_type" if key == "construction" and cover_build else "edition_format"
            if not any(o.field == key for o in snapshot.origins):
                if legacy in locked:
                    locked.append(key)
                if legacy in sources:
                    sources[key] = sources[legacy]
    if cover_build and "cover_type" in locked:
        locked.remove("cover_type")
    return IssueLibraryRead(
        summary_legacy_number=(
            summary_legacy_number(member) if member.values.alternative_number is None else None
        ),
        inherited_arcs=bool(arcs),
        arc_totals={c.name: c.total for c in member.tracked_chapters} if arcs else {},
        number_conflict=IssueNumberConflict(
            alternative=member.values.alternative_number,
            legacy=member.values.legacy_number,
            alternative_locked="alternative_number" in locked,
            legacy_locked=any(
                o.field == "legacy_number" and o.user_override for o in snapshot.origins
            ),
            legacy_selectable=can_transfer(member.values.legacy_number),
        )
        if pending(member.values, member.baseline)
        else None,
        publication_options=options,
        comicinfo_colors={flag.value: color.value for flag, color in FLAG_COLORS.items()},
        publication_notes=notes,
        inherited_genre_source=inherited["genres"].scope if "genres" in inherited else None,
        inherited_keyword_source=inherited["keywords"].scope if "keywords" in inherited else None,
        inherited_codes=codes,
        inherited_values={
            key: display_editor_value(default)
            for key, default in defaults.items()
            if default and not values[key] and key not in locked
        },
        provider_links=snapshot.reference_pages,
        primary_provider=snapshot.primary_provider,
        community_rating_count=score.votes if score else None,
        age_classification=rating.normalized if rating else None,
        confirmed_classification=rating.classification if rating else None,
        xml_rating_choice=rating.xml_choice
        if rating and rating.xml_choice == member.values.age_rating
        else None,
        revision=issue_library_revision(state),
        values=values,
        structured={
            key: rows
            for key in STRUCTURED_ISSUE_FIELDS
            if (
                rows := structured_rows(
                    arcs if key == "story_arcs" and arcs else getattr(member.values, key)
                )
            )
        },
        protected_fields=locked,
        source_labels={
            key: inherited[key].label
            if key in inherited
            else sources.get(key, "Library")
            if value
            else "None"
            for key, value in values.items()
        },
    )


async def save_issue_library(
    session: AsyncSession, issue_id: int, review: IssueMetadataEditorReview | IssueNumberResolution
) -> IssueLibraryRead:
    if isinstance(review, IssueMetadataEditorReview) and (
        not review.edits
        or not review.library_revision
        or any(
            key not in ISSUE_EDITOR_FIELDS or edit.protect is None
            for key, edit in review.edits.items()
        )
    ):
        raise ValueError("Select a library field and its refresh protection.")
    async with metadata_write_scope(session):
        state = await issue_editor_state(session, issue_id, lock=True)
        if issue_library_revision(state) != review.library_revision:
            raise ValueError("This issue changed. Reopen the editor to see the latest values.")
        member = state.issues[0]
        snapshot = _snapshot(state)
        conflict = pending(member.values, member.baseline)
        if isinstance(review, IssueNumberResolution):
            if not conflict:
                raise ValueError("There are no competing issue numbers to resolve.")
            resolved, baseline = consolidate(member.values, snapshot, review.number_choice)
            assert baseline is not None
            issue = await session.get(Issue, issue_id)
            assert issue is not None
            issue.alternative_number = resolved.alternative_number
            issue.legacy_number = None
            await save_metadata_baselines(
                session,
                [MetadataBaselineWrite(issue_id, baseline, member.baseline_revision)],
                workflow="editor",
            )
            await session.flush()
            return await read_issue_library(session, issue_id)
        if conflict:
            raise ValueError("Choose which alternative issue number to keep before editing.")
        origins = {o.field: o for o in snapshot.origins}
        values = member.values.model_dump()
        values["content_rating"] = edited_content_rating(state, review, origins)
        publication = await publication_for_locks(session, state, review)
        for key, edit in review.edits.items():
            if key == "content_rating":
                continue
            apply_library_field(state, key, edit, values, origins, publication=publication)
        if "interior_color" in review.edits:
            values["black_and_white"] = comicinfo_flag(values.get("interior_color"))
            origins["black_and_white"] = origins["interior_color"].model_copy(
                update={"field": "black_and_white"}
            )
        if review.edits.keys() & {"gtin", "isbn", "upc"}:
            gtin = barcode_gtin("gtin", values.get("gtin"))
            if gtin and (kind := native_kind(gtin)):
                retail = barcode_gtin(kind, values.get(kind))
                if retail and gtin.zfill(14) != retail.zfill(14):
                    raise ValueError(
                        f"The GTIN and {kind.upper()} disagree. Correct or clear one before saving."
                    )
        updated = snapshot.model_copy(
            update={
                "values": MetadataValues.model_validate(values),
                "origins": tuple(origins.values()),
                "diagnostics": tuple(
                    item
                    for item in snapshot.diagnostics
                    if not any(item.startswith(f"archive:issue:{field}:") for field in review.edits)
                ),
            }
        )
        if links := review.edits.get("web_links"):
            preferred = with_reference_pages(member, updated, links.primary_provider)
            updated = updated.model_copy(update={"primary_provider": preferred.primary_provider})
        issue = await session.get(Issue, issue_id)
        assert issue is not None
        changes = {}
        if (characters := review.edits.get("characters")) and characters.cast:
            changes = await issue_character_editor.validate(
                session, issue_id, updated.values.characters or (), characters.cast
            )
        subjects = await issue_subject_editor.validate(
            session,
            state,
            {k: getattr(updated.values, k) for k in review.subject_assignments},
            review.subject_assignments,
        )
        apply_issue_metadata_values(issue, updated.values)
        if "credits" in review.edits:
            await issue_credit_editor.save(
                session, issue_id, updated.values.credits, review.edits["credits"].billing
            )
        await save_metadata_baselines(
            session,
            [MetadataBaselineWrite(issue_id, updated, member.baseline_revision)],
            workflow="editor",
        )
        await issue_character_editor.save(session, issue_id, changes)
        await issue_subject_editor.save(session, issue_id, subjects)
        await session.flush()
        return await read_issue_library(session, issue_id)
