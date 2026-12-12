"""Revision-bound, library-only descriptive overrides; never a catalog or file command."""

from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.core.story_arc_identity import normalize_story_arc_name
from pullbox.models import StoryArc
from pullbox.models.publisher import Publisher
from pullbox.models.story_arc import StoryArcLifecycle
from pullbox.schemas.metadata_snapshot import (
    FieldOrigin,
    MetadataSnapshot,
    MetadataValues,
    field_domain,
)
from pullbox.schemas.story_arc_editor import ArcEditorField, ArcEditorPatch, ArcEditorState
from pullbox.services.metadata_arc_baselines import verified_arc_identities
from pullbox.services.metadata_baselines import (
    MetadataBaselineWrite,
    load_metadata_baseline,
    save_metadata_baselines,
)
from pullbox.services.metadata_editor_origins import (
    origin_label,
    retained_source,
    verified_selection,
)
from pullbox.services.story_arc_catalog_persistence import publisher_id
from pullbox.services.story_arc_service import (
    StoryArcConflictError,
    StoryArcNotFoundError,
    StoryArcService,
)

KIND = MetadataEntityKind.STORY_ARC
FIELDS: tuple[ArcEditorField, ...] = ("title", "publisher", "description")


async def arc_metadata_editor(
    session: AsyncSession, arc_id: int, patch: ArcEditorPatch | None = None
) -> ArcEditorState:
    if patch is not None:
        # Claim before reading placements or the baseline, even on SQLite.
        claimed = await session.scalar(
            update(StoryArc)
            .where(
                StoryArc.id == arc_id,
                StoryArc.lifecycle == StoryArcLifecycle.ACTIVE,
                StoryArc.revision == patch.expected_revision,
            )
            .values(revision=StoryArc.revision)
            .returning(StoryArc.id)
        )
        if claimed is None:
            raise StoryArcConflictError(
                "This arc changed or is no longer active. Reopen the editor before saving."
            )
    arc = await session.get(StoryArc, arc_id, populate_existing=True)
    if arc is None:
        raise StoryArcNotFoundError("Story Arc not found.")
    if arc.lifecycle != StoryArcLifecycle.ACTIVE:
        raise StoryArcConflictError("Archived Story Arcs cannot be edited.")
    publisher = await session.scalar(select(Publisher.name).where(Publisher.id == arc.publisher_id))
    current: dict[ArcEditorField, str | None] = {
        "title": arc.name,
        "description": arc.description,
        "publisher": publisher,
    }
    locked = await StoryArcService._has_managed_placements(session, story_arc_id=arc_id)
    saved = await load_metadata_baseline(session, KIND, arc_id)
    previous = saved.snapshot if saved else None
    origins = {o.field: o for o in previous.origins} if previous else {}
    # Refresh also preserves values changed outside the editor since the baseline.
    protected = {
        key
        for key in FIELDS
        if (key in origins and origins[key].user_override)
        or (previous and getattr(previous.values, key) != current[key])
    }
    protection = patch.protection if patch else {}
    selections = patch.selections if patch else {}
    if patch and any(
        key not in patch.model_fields_set or not getattr(patch, key) for key in selections
    ):
        raise StoryArcConflictError("Select a value for each chosen source.")
    changed = {
        key: getattr(patch, key)
        for key in FIELDS
        if patch and key in patch.model_fields_set and getattr(patch, key) != current[key]
    }
    if (protected & changed.keys()) - protection.keys():
        raise StoryArcConflictError("Unlock protected fields before changing their values.")
    edited = (
        set(changed)
        | set(selections)
        | {key for key, value in protection.items() if value != (key in protected)}
    )
    if edited:
        identities = await verified_arc_identities(session, arc_id)
        if previous and not set(previous.identities).issubset(identities):
            raise StoryArcConflictError(
                "The saved metadata belongs to different provider links. "
                "Review the links before editing."
            )
        if "title" in changed:
            if locked:
                raise StoryArcConflictError(
                    "The title is used by managed arc copies or links and cannot be renamed here."
                )
            arc.name = changed["title"]
            arc.normalized_name = normalize_story_arc_name(arc.name)
        if "publisher" in changed:
            arc.publisher_id = await publisher_id(session, changed["publisher"])
        if "description" in changed:
            arc.description = changed["description"]
        values = (
            previous.values
            if previous
            else MetadataValues.model_validate({**current, "image_url": arc.cover_url})
        )
        now = datetime.now(UTC)
        current.update(changed)
        for key in sorted(edited):
            protect = protection.get(key, key in protected)
            copied_from = None
            if key in selections:
                try:
                    copied_from = verified_selection(
                        selections[key], KIND, arc_id, key, current[key] or "", identities
                    )
                except ValueError as exc:
                    raise StoryArcConflictError(str(exc)) from exc
            elif previous and getattr(previous.values, key) == current[key]:
                copied_from = retained_source(origins.get(key))
            if protect:
                protected.add(key)
            else:
                protected.discard(key)
            origins[key] = FieldOrigin(
                field=key,
                domain=field_domain(KIND, key),
                observed_at=now,
                user_override=protect,
                provider_managed=not protect,
                copied_from=copied_from,
            )
        snapshot = MetadataSnapshot(
            **(
                previous.model_dump(exclude={"identities", "values", "origins"})
                if previous
                else {"entity_kind": KIND}
            ),
            identities=identities,
            values=values.model_copy(update={key: current[key] for key in edited}),
            origins=tuple(origins.values()),
        )
        await save_metadata_baselines(
            session, [MetadataBaselineWrite(arc_id, snapshot, saved.revision if saved else 0)]
        )
        arc.revision += 1
        await session.flush()
    labels: dict[str, str | None] = {}
    for key in FIELDS:
        origin = origins.get(key)
        if not current[key]:
            labels[key] = None
        elif (
            origin
            and origin.copied_from
            and (key in edited or (previous and getattr(previous.values, key) == current[key]))
        ):
            labels[key] = origin_label(origin)
        elif key in protected or (origin and origin.provider_managed):
            labels[key] = "Custom"
        else:
            labels[key] = origin_label(origin) if origin else None
    return ArcEditorState(
        revision=arc.revision,
        title=arc.name,
        description=arc.description,
        publisher=current["publisher"],
        title_locked=locked,
        protected_fields=[f for f in FIELDS if f in protected],
        source_labels=labels,
    )
