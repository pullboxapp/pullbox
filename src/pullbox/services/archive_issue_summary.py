"""Project GCD's HTML-escaped plain notes for text editors and XML serializers."""

from html import unescape

from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.schemas.metadata_snapshot import MetadataSnapshot


def plain_issue_summary(snapshot: MetadataSnapshot | None, value: str | None) -> str | None:
    if (
        value
        and "&" in value
        and snapshot is not None
        and snapshot.entity_kind is MetadataEntityKind.ISSUE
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


def archive_render_issue(issue: MetadataSnapshot) -> MetadataSnapshot:
    summary = plain_issue_summary(issue, issue.values.description)
    if summary == issue.values.description:
        return issue
    return issue.model_copy(
        update={"values": issue.values.model_copy(update={"description": summary})}
    )
