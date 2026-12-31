"""Fill absent creator observations from the library alone, in resumable batches."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

from sqlalchemy import String, cast, or_, select

from pullbox.models import (
    ContentCredit,
    Creator,
    CreatorCredit,
    CreatorProfile,
    Issue,
    IssueContent,
    IssueCreator,
    Series,
)
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.models.metadata_identity import SeriesExternalIdentity as Parent
from pullbox.providers.metadata.gcd_creator_registry import add_credit, credit_scope
from pullbox.schemas.creator import CreatorEvidence, Scope, billing
from pullbox.services import registry_owner
from pullbox.services.creator_registry import LEGACY_CV, credit_key, index_credits, keyed

if TYPE_CHECKING:
    from sqlalchemy import Select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from pullbox.core.metadata_identity import IdentityNamespace

_BATCH = 25
_MAX = 4096
_KINDS: dict[str, Scope] = {
    "story": "story",
    "preview": "preview",
    "supplement": "supplement",
    "unclassified": "supplement",
}


@dataclass(frozen=True)
class IndexResult:
    issues: int
    credits: int


def pending_links() -> Select[int, int, IdentityNamespace, str, str]:
    """Only consider verified pairs without existing billing in the same scope."""
    legacy = (
        (Link.identity_namespace == "comicvine")
        & (Link.external_id == cast(Issue.comicvine_id, String))
        & (Parent.external_id == cast(Series.comicvine_id, String))
        & Issue.id.in_(
            select(IssueCreator.issue_id)
            .join(Creator, Creator.id == IssueCreator.creator_id)
            .where(Creator.comicvine_id > 0)
        )
    )
    stories = Link.identity_namespace.in_(("locg", "gcd")) & Issue.id.in_(
        select(IssueContent.issue_id)
        .join(ContentCredit, ContentCredit.content_id == IssueContent.id)
        .where(
            or_(
                ContentCredit.linked_person_id.is_not(None),
                ContentCredit.creator_external_id.is_not(None),
            )
        )
    )
    indexed = select(CreatorCredit.id).where(
        CreatorCredit.identity_id == Link.id,
        or_(
            Link.identity_namespace == "comicvine",
            (CreatorCredit.source.in_(("locg", "gcd_local")))
            & CreatorCredit.content_external_id.is_not(None),
        ),
    )
    return (
        select(Issue.id, Link.id, Link.identity_namespace, Link.external_id, Parent.external_id)
        .select_from(Issue)
        .join(Series, Series.id == Issue.series_id)
        .join(Link, Link.issue_id == Issue.id)
        .join(
            Parent,
            (Parent.series_id == Issue.series_id)
            & (Parent.identity_namespace == Link.identity_namespace),
        )
        .where(
            Link.verification_state == "verified",
            Parent.verification_state == "verified",
            legacy | stories,
            ~indexed.exists(),
        )
        .order_by(Issue.id, Link.id)
    )


async def saved_credits(
    db: AsyncSession, iid: int, source: str, issue: str, series: str
) -> tuple[CreatorEvidence, ...]:
    items: list[CreatorEvidence] = []
    if source == LEGACY_CV:
        credits = await db.execute(
            select(Creator.comicvine_id, Creator.name, IssueCreator.role)
            .join(IssueCreator, IssueCreator.creator_id == Creator.id)
            .where(IssueCreator.issue_id == iid, Creator.comicvine_id > 0)
            .order_by(Creator.id)
            .limit(_MAX + 1)
        )
        for person, name, role in credits:
            # Preserve the complete selected value to detect a later edit to a multi-role row.
            items.extend(
                item.model_copy(update={"raw_role": role}) for item in billing(person, name, role)
            )
    else:
        rows = (
            await db.execute(
                select(IssueContent, ContentCredit)
                .join(ContentCredit, ContentCredit.content_id == IssueContent.id)
                .where(
                    IssueContent.issue_id == iid,
                    IssueContent.source == source,
                    IssueContent.issue_external_id == issue,
                    IssueContent.series_external_id == series,
                )
                .order_by(IssueContent.sequence_number, IssueContent.id, ContentCredit.position)
                .limit(_MAX + 1)
            )
        ).all()
        if len(rows) > _MAX:
            return ()
        for entry, c in rows:
            if source == "locg":
                kind = _KINDS.get(entry.content_kind or "")
                if c.credit_scope == "story" and kind is not None and c.uncertain is not True:
                    items.extend(
                        billing(
                            c.linked_person_id,
                            c.literal_text,
                            c.role,
                            scope=kind,
                            content=entry.external_id,
                        )
                    )
            elif c.uncertain is False and c.creator_external_id:
                add_credit(
                    items,
                    c.creator_external_id,
                    c.credited_as or c.creator_name,
                    c.role,
                    credit_scope(entry.content_type),
                    entry.external_id,
                    c.external_id,
                    c.name_external_id,
                    c.role_external_id,
                    credit_name=c.credit_name,
                )
    return tuple(keyed(tuple(items)).values()) if len(items) <= _MAX else ()


async def reconcile_text_credits(
    db: AsyncSession, iid: int, source: str, issue: str, series: str, entries: list[IssueContent]
) -> int:
    """Rekey an exact legacy story credit only when the saved attribution proves its scope."""
    prose = {
        e.external_id
        for e in entries
        if e.content_kind == "supplement" and e.content_type.strip().casefold() == "text story"
    }
    if not prose or source not in {"locg", "gcd_local", "gcd_api_v2"}:
        return 0
    namespace = "locg" if source == "locg" else "gcd"
    owner = await registry_owner.resolve(db, iid, namespace, issue, series)
    if owner is None:
        return 0
    billing = await saved_credits(db, iid, source, issue, series)
    targets = keyed(
        tuple(
            item
            for item in billing
            if item.scope == "supplement" and item.content_external_id in prose
        )
    )
    if not targets:
        return 0
    rows = {
        row.credit_key: (row, person)
        for row, person in await db.execute(
            select(CreatorCredit, CreatorProfile.external_id)
            .join(CreatorProfile, CreatorProfile.id == CreatorCredit.profile_id)
            .where(
                CreatorCredit.identity_id == owner.identity_id,
                CreatorCredit.source == source,
                CreatorProfile.namespace == namespace,
            )
            .with_for_update()
        )
    }
    changed = 0
    for key, item in targets.items():
        legacy = item.model_copy(update={"scope": "story"})
        old_key = credit_key(legacy)
        if key in rows or old_key not in rows:
            continue
        row, person = rows[old_key]
        if (
            row.scope == "story"
            and person == item.person_id
            and row.content_external_id == item.content_external_id
            and row.credit_id == item.credit_id
            and row.role_id == item.role_id
            and row.name_id == item.name_id
            and row.role == item.role
            and all(getattr(row, field) == value for field, value in asdict(owner).items())
        ):
            row.scope, row.credit_key = item.scope, key
            changed += 1
    if changed:
        await db.flush()
    return changed


async def index_saved(
    factory: async_sessionmaker[AsyncSession], *, series_id: int | None = None, apply: bool = False
) -> IndexResult:
    """Preview by default. Never load provider clients, change selected credits or rewrite files."""
    query = pending_links()
    if series_id is not None:
        query = query.where(Series.id == series_id)
    if apply:
        query = query.with_for_update()
    issues = credits = last_issue = last_link = last_indexed = 0
    while True:
        async with factory.begin() as db:
            rows = (
                await db.execute(
                    query.where(
                        (Issue.id > last_issue) | ((Issue.id == last_issue) & (Link.id > last_link))
                    ).limit(_BATCH)
                )
            ).all()
            if not rows:
                break
            for iid, link_id, ns, issue, series in rows:
                last_issue, last_link = iid, link_id
                source = {"gcd": "gcd_local", "locg": "locg", "comicvine": LEGACY_CV}[ns]
                items = await saved_credits(db, iid, source, issue, series)
                if not items:
                    continue
                if apply:
                    await index_credits(db, iid, source, issue, series, items)
                if iid != last_indexed:
                    issues += 1
                    last_indexed = iid
                credits += len(items)
        if len(rows) < _BATCH:
            break
    return IndexResult(issues=issues, credits=credits)
