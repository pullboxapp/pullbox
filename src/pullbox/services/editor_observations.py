"""Last verified API comparisons. These are choices, never refresh inputs."""

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models.metadata_identity import (
    IssueExternalIdentity as IssueLink,
)
from pullbox.models.metadata_identity import (
    IssueProviderObservation,
    SeriesProviderObservation,
    StoryArcProviderObservation,
)
from pullbox.models.metadata_identity import (
    SeriesExternalIdentity as ParentLink,
)
from pullbox.models.story_arc import StoryArcExternalIdentity as ArcLink
from pullbox.schemas.metadata_sources import ProviderIssueRead, ProviderStoryArcRead, SourceStatus
from pullbox.services.metadata_story_titles import single_story_title

if TYPE_CHECKING:
    from collections.abc import Sequence

TRANSIENT = {SourceStatus.TIMEOUT, SourceStatus.UNAVAILABLE, SourceStatus.RATE_LIMITED}
_VERIFIED = IdentityVerificationState.VERIFIED


@dataclass(frozen=True)
class Binding:
    id: int
    revision: int
    parent_id: int | None = None
    parent_revision: int | None = None


type Bindings = dict[IdentityNamespace, Binding]


async def store_series(
    session: AsyncSession,
    identity_id: int,
    external_id: str,
    evidence: dict[str, object],
    checked_at: datetime,
) -> None:
    """Keep the newest comparison for this exact link, inside the caller's transaction."""
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    stmt = insert(SeriesProviderObservation).values(
        identity_id=identity_id,
        external_id=external_id,
        values_json=evidence,
        checked_at=checked_at,
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[SeriesProviderObservation.identity_id],
            set_={
                "external_id": external_id,
                "values_json": evidence,
                "checked_at": checked_at,
                "updated_at": func.now(),
            },
            where=SeriesProviderObservation.checked_at <= checked_at,
        )
    )


async def issue_bindings(session: AsyncSession, issue_id: int, series_id: int) -> Bindings:
    return (await issue_bindings_for(session, [issue_id], series_id)).get(issue_id, {})


async def issue_bindings_for(
    session: AsyncSession, issue_ids: "Sequence[int]", series_id: int
) -> dict[int, Bindings]:
    rows = await session.execute(
        select(
            IssueLink.issue_id,
            IssueLink.identity_namespace,
            IssueLink.id,
            IssueLink.revision,
            ParentLink.id,
            ParentLink.revision,
        )
        .join(ParentLink, ParentLink.identity_namespace == IssueLink.identity_namespace)
        .where(
            IssueLink.issue_id.in_(issue_ids),
            ParentLink.series_id == series_id,
            IssueLink.verification_state == _VERIFIED,
            ParentLink.verification_state == _VERIFIED,
        )
    )
    result: dict[int, Bindings] = {}
    for issue_id, namespace, pk, rev, parent, parent_rev in rows:
        result.setdefault(issue_id, {})[namespace] = Binding(pk, rev, parent, parent_rev)
    return result


async def arc_bindings(session: AsyncSession, arc_id: int) -> Bindings:
    rows = await session.execute(
        select(ArcLink.source, ArcLink.id, ArcLink.revision).where(
            ArcLink.story_arc_id == arc_id,
            ArcLink.namespace == "story_arc",
            ArcLink.source.in_([ns.value for ns in IdentityNamespace]),
            ArcLink.verification_state == _VERIFIED,
        )
    )
    return {IdentityNamespace(source): Binding(pk, rev) for source, pk, rev in rows}


async def retained[T: (ProviderIssueRead, ProviderStoryArcRead)](
    session: AsyncSession,
    bindings: Bindings,
    model: type[T],
) -> dict[MetadataSource, tuple[datetime, T] | None]:
    if not bindings:
        return {}
    ids = [b.id for b in bindings.values()]
    records: Sequence[IssueProviderObservation | StoryArcProviderObservation]
    if model is ProviderIssueRead:
        records = (
            await session.scalars(
                select(IssueProviderObservation).where(
                    IssueProviderObservation.identity_id.in_(ids)
                )
            )
        ).all()
    else:
        records = (
            await session.scalars(
                select(StoryArcProviderObservation).where(
                    StoryArcProviderObservation.identity_id.in_(ids)
                )
            )
        ).all()
    return validated(records, bindings, model)


def validated[T: (ProviderIssueRead, ProviderStoryArcRead)](
    records: "Sequence[IssueProviderObservation | StoryArcProviderObservation]",
    bindings: Bindings,
    model: type[T],
) -> dict[MetadataSource, tuple[datetime, T] | None]:
    """Apply the same identity and revision checks to individual and batched reads."""
    result: dict[MetadataSource, tuple[datetime, T] | None] = {}
    for record in records:
        try:
            source = MetadataSource(record.source)
            # An invalidated comparison must also block unversioned transport
            # cache values until the user checks this provider again.
            result[source] = None
            link = bindings.get(source.identity_namespace)
            if (
                not link
                or link.id != record.identity_id
                or link.revision != record.identity_revision
            ):
                continue
            if isinstance(record, IssueProviderObservation) and (
                link.parent_id != record.parent_id or link.parent_revision != record.parent_revision
            ):
                continue
            result[source] = (record.checked_at, model.model_validate(record.values_json))
        except ValueError:
            # An obsolete observation must not make the editor unusable.
            continue
    return result


async def remember(
    session: AsyncSession,
    bindings: Bindings,
    detail: ProviderIssueRead | ProviderStoryArcRead,
    started: datetime,
) -> None:
    link = bindings.get(detail.identity_namespace)
    if not link:
        return
    table = (
        IssueProviderObservation
        if isinstance(detail, ProviderIssueRead)
        else StoryArcProviderObservation
    )
    # Persist typed bibliographic facts and cross-IDs for revalidation. Never retain
    # URLs, chapter lists, signed UI selections or the raw API response.
    values = detail.model_dump(
        mode="json",
        exclude_none=True,
        exclude={
            "image_url",
            "resource_url",
            "issue_external_ids",
            "declared_issue_count",
            "membership_complete",
            "order_basis",
            "warnings",
            "also_from",
        },
    )
    if (
        isinstance(detail, ProviderIssueRead)
        and not (detail.title or "").strip()
        and (title := single_story_title(detail.indexed_contents))
    ):
        values["story_title_choice"] = title
    if (
        isinstance(detail, ProviderIssueRead)
        and detail.source == MetadataSource.GCD_API_V2
        and detail.issue_number_text == "[nn]"
        and detail.edition_printing
    ):
        values["edition_printing"] = asdict(detail.edition_printing)
    await store(session, table, link, detail.source.value, values, started)


async def store(
    session: AsyncSession,
    table: type[IssueProviderObservation] | type[StoryArcProviderObservation],
    link: Binding,
    source: str,
    values: dict[str, object],
    started: datetime,
) -> bool:
    fields: dict[str, object] = {
        "identity_revision": link.revision,
        "values_json": values,
        "checked_at": started,
    }
    if table is IssueProviderObservation:
        fields.update(parent_id=link.parent_id, parent_revision=link.parent_revision)
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    stmt = insert(table).values(identity_id=link.id, source=source, **fields)
    accepted = await session.scalar(
        stmt.on_conflict_do_update(
            index_elements=[table.identity_id, table.source],
            set_={**fields, "updated_at": func.now()},
            where=table.checked_at <= started,
        ).returning(table.identity_id)
    )
    return accepted is not None
