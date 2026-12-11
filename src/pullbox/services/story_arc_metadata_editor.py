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
from pullbox.schemas.story_arc_editor import ArcEditorPatch, ArcEditorState
from pullbox.services.metadata_arc_baselines import verified_arc_identities
from pullbox.services.metadata_baselines import (
    MetadataBaselineWrite,
    load_metadata_baseline,
    save_metadata_baselines,
)
from pullbox.services.story_arc_catalog_persistence import publisher_id
from pullbox.services.story_arc_service import (
    StoryArcConflictError,
    StoryArcNotFoundError,
    StoryArcService,
)

KIND = MetadataEntityKind.STORY_ARC
FIELDS = ("title", "description", "publisher")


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
    current = {"title": arc.name, "description": arc.description, "publisher": publisher}
    locked = await StoryArcService._has_managed_placements(session, story_arc_id=arc_id)
    saved = await load_metadata_baseline(session, KIND, arc_id)
    previous = saved.snapshot if saved else None
    origins = {o.field: o for o in previous.origins} if previous else {}
    changed = {
        key: getattr(patch, key)
        for key in FIELDS
        if patch and key in patch.model_fields_set and getattr(patch, key) != current[key]
    }
    if changed:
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
        for key in changed:
            origins[key] = FieldOrigin(
                field=key, domain=field_domain(KIND, key), observed_at=now, user_override=True
            )
        snapshot = MetadataSnapshot(
            **(
                previous.model_dump(exclude={"identities", "values", "origins"})
                if previous
                else {"entity_kind": KIND}
            ),
            identities=identities,
            values=values.model_copy(update=changed),
            origins=tuple(origins.values()),
        )
        await save_metadata_baselines(
            session, [MetadataBaselineWrite(arc_id, snapshot, saved.revision if saved else 0)]
        )
        arc.revision += 1
        current.update(changed)
        await session.flush()
    return ArcEditorState(
        revision=arc.revision,
        title=arc.name,
        description=arc.description,
        publisher=current["publisher"],
        title_locked=locked,
        protected_fields=[f for f in FIELDS if f in origins and origins[f].user_override],
    )
