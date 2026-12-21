"""Single-issue library edits. Never open, move or write an archive here."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError
from pullbox.core.issue_barcodes import barcode_gtin, native_kind
from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.core.metadata_plain_text import plain_description
from pullbox.models import Issue, Series
from pullbox.schemas.issue_metadata_editor import (
    ISSUE_EDITOR_FIELDS,
    STRUCTURED_ISSUE_FIELDS,
    IssueLibraryRead,
    IssueMetadataEditorReview,
)
from pullbox.schemas.metadata_snapshot import (
    MetadataSnapshot,
    MetadataValues,
)
from pullbox.services.issue_metadata_editor import (
    apply_library_field,
    display_editor_value,
    edited_content_rating,
    issue_library_revision,
    structured_rows,
)
from pullbox.services.issue_reference_pages import with_reference_pages
from pullbox.services.metadata_assembly import assemble_metadata
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_credits import write_issue_credits
from pullbox.services.metadata_editor_origins import saved_field_sources
from pullbox.services.metadata_entity_values import apply_issue_metadata_values
from pullbox.services.metadata_issue_ratings import accepted_rating
from pullbox.services.metadata_series_refresh_state import (
    SeriesRefreshState,
    read_series_refresh_state,
)
from pullbox.services.metadata_writer_identity import metadata_write_scope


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


def library_read(state: SeriesRefreshState) -> IssueLibraryRead:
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
    rating = member.values.content_rating
    score = accepted_rating(member.baseline)
    defaults = {
        "genres": state.series.values.genres,
        "keywords": state.series.values.keywords,
        "imprint": state.series_imprint,
    }
    return IssueLibraryRead(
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
            if (rows := structured_rows(getattr(member.values, key)))
        },
        protected_fields=locked,
        source_labels={
            key: sources.get(key, "Custom") if value else "None" for key, value in values.items()
        },
    )


async def save_issue_library(
    session: AsyncSession, issue_id: int, review: IssueMetadataEditorReview
) -> IssueLibraryRead:
    if (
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
        origins = {o.field: o for o in snapshot.origins}
        values = member.values.model_dump()
        values["content_rating"] = edited_content_rating(state, review, origins)
        for key, edit in review.edits.items():
            if key == "content_rating":
                continue
            apply_library_field(state, key, edit, values, origins)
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
        apply_issue_metadata_values(issue, updated.values)
        if "credits" in review.edits:
            await write_issue_credits(session, {issue_id: updated.values.credits})
        await save_metadata_baselines(
            session, [MetadataBaselineWrite(issue_id, updated, member.baseline_revision)]
        )
        await session.flush()
        return library_read(await issue_editor_state(session, issue_id))
