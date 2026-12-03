"""Project GCD's HTML-escaped catalog notes at plain-text output boundaries."""

from html import unescape

from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.schemas.metadata_snapshot import MetadataSnapshot


def plain_description(snapshot: MetadataSnapshot | None, value: str | None) -> str | None:
    if (
        value
        and "&" in value
        and snapshot is not None
        and snapshot.entity_kind in {MetadataEntityKind.SERIES, MetadataEntityKind.ISSUE}
        and value == snapshot.values.description
        and any(
            o.field == "description"
            and not o.user_override
            and o.source in {MetadataSource.GCD_LOCAL, MetadataSource.GCD_API_V2}
            for o in snapshot.origins
        )
    ):
        return unescape(value)
    return value


def plain_description_snapshot(snapshot: MetadataSnapshot) -> MetadataSnapshot:
    """Use only on the library snapshot, never on an already-serialized description."""
    summary = plain_description(snapshot, snapshot.values.description)
    if summary == snapshot.values.description:
        return snapshot
    return snapshot.model_copy(
        update={"values": snapshot.values.model_copy(update={"description": summary})}
    )
