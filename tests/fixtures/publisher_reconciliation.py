"""Library records with the publisher spelling present before the upgrade."""

from datetime import UTC, datetime

from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.models import Issue, Series, StoryArc
from pullbox.schemas.metadata_snapshot import (
    FieldOrigin,
    MetadataSnapshot,
    MetadataValues,
    field_domain,
)
from pullbox.services.metadata_baselines import (
    MetadataBaselineWrite,
    save_metadata_baselines,
)


async def entry(db, owner, title, *, arc=False, locked=False, value=None):
    entity = StoryArc(name=title) if arc else Series(title=title, sort_title=title)
    entity.publisher_id = owner.id
    db.add(entity)
    await db.flush()
    kind = Kind.STORY_ARC if arc else Kind.SERIES
    snapshot = MetadataSnapshot(
        entity_kind=kind,
        identities=(),
        values=MetadataValues(title=title, publisher=value or owner.name),
        origins=(
            FieldOrigin(
                field="publisher",
                domain=field_domain(kind, "publisher"),
                observed_at=datetime.now(UTC),
                user_override=locked,
            ),
        ),
    )
    await save_metadata_baselines(db, [MetadataBaselineWrite(entity.id, snapshot)])
    return entity


async def imprint_snapshot(db, record, value, *, locked=False):
    kind = Kind.ISSUE if isinstance(record, Issue) else Kind.SERIES
    snapshot = MetadataSnapshot(
        entity_kind=kind,
        identities=(),
        values=MetadataValues(imprint=value),
        origins=(
            FieldOrigin(
                field="imprint",
                domain=field_domain(kind, "imprint"),
                copied_from="ComicInfo.xml" if kind == Kind.ISSUE and value else None,
                provider_managed=kind == Kind.ISSUE and not locked,
                user_override=locked,
                observed_at=datetime.now(UTC),
            ),
        ),
    )
    await save_metadata_baselines(db, [MetadataBaselineWrite(record.id, snapshot)])
