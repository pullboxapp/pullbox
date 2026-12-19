"""Resolve and recheck verified ownership for character and creator observations."""

from dataclasses import dataclass

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from pullbox.models import Issue, Series
from pullbox.models.issue import IssueType
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.models.metadata_identity import IssueIdentityEvent as Event
from pullbox.models.metadata_identity import SeriesExternalIdentity as Parent
from pullbox.models.registry_owner import RegistryOwner
from pullbox.models.series import SeriesType
from pullbox.services.locg_editions import linked_edition


@dataclass(frozen=True)
class Owner:
    identity_id: int
    parent_id: int | None
    edition_event_id: int | None = None
    edition_series_id: int | None = None
    edition_revision: int | None = None
    edition_parent_external_id: str | None = None


async def resolve(
    db: AsyncSession, iid: int, namespace: str, external: str, parent: str
) -> Owner | None:
    binding = (
        await db.execute(
            select(Link.id, Parent.id)
            .select_from(Issue)
            .join(Link, Link.issue_id == Issue.id)
            .join(Parent, Parent.series_id == Issue.series_id)
            .where(
                Issue.id == iid,
                Link.identity_namespace == namespace,
                Link.external_id == external,
                Link.verification_state == "verified",
                Parent.identity_namespace == namespace,
                Parent.external_id == parent,
                Parent.verification_state == "verified",
            )
            .with_for_update()
        )
    ).one_or_none()
    if binding:
        return Owner(*binding)
    if namespace != "locg":
        return None
    sid = await db.scalar(select(Issue.series_id).where(Issue.id == iid).with_for_update())
    if sid is None:
        return None
    edition = await linked_edition(db, sid)
    if not edition or (edition.issue_id, edition.external_id, edition.parent_id) != (
        iid,
        external,
        parent,
    ):
        return None
    return Owner(edition.identity_id, None, edition.event_id, sid, edition.revision, parent)


def verified(row: type[RegistryOwner]) -> ColumnElement[bool]:
    """Correlate to the current issue link; a new confirmation cannot revive old evidence."""
    sibling = aliased(Issue)
    catalog = aliased(Parent)
    publication = aliased(Series)
    event = aliased(Event)
    latest = (
        select(event.id)
        .where(
            event.issue_id == Issue.id,
            event.identity_namespace == "locg",
            event.external_id == Link.external_id,
        )
        .order_by(event.id.desc())
        .limit(1)
        .correlate(Issue, Link)
        .scalar_subquery()
    )
    normal = (
        (Parent.series_id == Issue.series_id)
        & (Parent.identity_namespace == Link.identity_namespace)
        & (Parent.verification_state == "verified")
    )
    standalone = (
        row.parent_id.is_(None)
        & (Link.identity_namespace == "locg")
        & (row.edition_revision == Link.revision)
        & (row.edition_series_id == Issue.series_id)
        & (row.edition_event_id == latest)
        & select(Event.id)
        .where(Event.id == row.edition_event_id, Event.verification_state == "verified")
        .exists()
        & select(publication.id)
        .where(
            publication.id == Issue.series_id,
            (publication.series_type != SeriesType.STANDARD)
            | (Issue.issue_type != IssueType.ISSUE),
        )
        .exists()
        & ~select(sibling.id)
        .where(sibling.series_id == Issue.series_id, sibling.id != Issue.id)
        .exists()
        & ~select(catalog.id)
        .where(catalog.series_id == Issue.series_id, catalog.identity_namespace == "locg")
        .exists()
    )
    return (Link.verification_state == "verified") & (normal | standalone)
