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
    LIBRARY_ISSUE_FIELDS,
    IssueLibraryRead,
    IssueMetadataEditorReview,
)
from pullbox.schemas.metadata_snapshot import (
    FieldOrigin,
    MetadataSnapshot,
    MetadataValues,
    field_domain,
)
from pullbox.services.issue_metadata_editor import (
    custom_issue_value,
    display_editor_value,
    edited_content_rating,
    issue_edit_source,
    issue_library_revision,
)
from pullbox.services.metadata_assembly import assemble_metadata
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_credits import write_issue_credits
from pullbox.services.metadata_editor_origins import saved_field_sources
from pullbox.services.metadata_entity_values import apply_issue_metadata_values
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
    snapshot = _snapshot(state)
    sources = saved_field_sources(member)
    locked = [
        o.field for o in snapshot.origins if o.user_override and o.field in LIBRARY_ISSUE_FIELDS
    ]
    values = {
        field: display_editor_value(getattr(member.values, field)) for field in LIBRARY_ISSUE_FIELDS
    }
    values["description"] = plain_description(member.baseline, member.values.description) or ""
    rating = member.values.content_rating
    return IssueLibraryRead(
        age_classification=rating.normalized if rating else None,
        confirmed_classification=rating.classification if rating else None,
        xml_rating_choice=rating.xml_choice
        if rating and rating.xml_choice == member.values.age_rating
        else None,
        revision=issue_library_revision(state),
        values=values,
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
            key not in LIBRARY_ISSUE_FIELDS or edit.protect is None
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
            if edit.source == "custom" and isinstance(edit.value, str):
                values[key] = custom_issue_value(key, edit.value)
            elif edit.source == "clear":
                values[key] = () if key == "credits" else None
            elif edit.source in {"library", "reset"}:
                if key == "description":
                    values[key] = plain_description(member.baseline, member.values.description)
            else:
                raise ValueError("Only local corrections can be saved to the library.")
            origins[key] = FieldOrigin(
                field=key,
                domain=field_domain(snapshot.entity_kind, key),
                observed_at=datetime.now(UTC),
                user_override=bool(edit.protect),
                provider_managed=not edit.protect,
                copied_from=issue_edit_source(state, key, edit, origins.get(key)),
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
