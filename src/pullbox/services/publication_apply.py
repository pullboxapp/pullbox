"""Save selected publication facts without syncing files or fetching providers."""

import hashlib
import json
from dataclasses import asdict

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.models import Issue, Series
from pullbox.models.issue_edition import IssueEdition
from pullbox.models.metadata_baseline import IssueMetadataBaseline, SeriesMetadataBaseline
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.publication import PublicationClassification
from pullbox.services import metadata_journal as journal
from pullbox.services import publication_reconciliation as review
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.publication_classification import fill_missing
from pullbox.services.publication_evidence import Catalogs
from pullbox.services.publication_reconciliation import Change, Preview


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="reconcile-publications-v1")


def _fingerprint(plan: Preview) -> str:
    data = asdict(plan)
    data.pop("applied")
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def confirmation(plan: Preview, user_id: int) -> str:
    return _signer().dumps([user_id, _fingerprint(plan)])


async def apply(
    db: AsyncSession,
    user_id: int,
    token: str,
    selected: list[str],
    *,
    query: str = "",
    page: int = 1,
) -> int:
    try:
        proof = _signer().loads(token, max_age=900)
    except BadSignature as exc:
        raise ValueError("Invalid or expired publication preview.") from exc
    wanted = set(selected)
    if not wanted or len(wanted) != len(selected) or proof[0] != user_id:
        raise ValueError("Invalid publication selection.")

    plan = await review.preview(db, query=query, page=page)
    if proof[1] != _fingerprint(plan) or not wanted.issubset(plan.ready_codes):
        raise ValueError("The publication preview changed.")
    return await apply_verified(db, plan, wanted)


async def apply_verified(db: AsyncSession, plan: Preview, wanted: set[str]) -> int:
    """Use the selected page only as evidence. Publish the live, locked comparison."""
    if not wanted or not wanted.issubset(plan.ready_codes):
        raise ValueError("Invalid publication selection.")
    changes = [item for item in plan.changes if item.code in wanted]
    groups = {g.series.id: g for g in plan.groups}
    verified: list[Change] = []
    catalogs = await Catalogs.open(db, await read_source_policies(db))
    async with metadata_write_scope(db):
        # Recheck just the affected families after taking the write locks. A series
        # default can change the evidence for a child, so check all before writing.
        locked = []
        for sid in sorted({item.series_id for item in changes}):
            series = await db.scalar(
                select(Series)
                .where(Series.id == sid)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if not series:
                raise ValueError("The selected series is no longer available.")
            if db.get_bind().dialect.name == "postgresql":
                issue_ids = {
                    c.local_id for c in changes if c.series_id == sid and c.kind == Kind.ISSUE
                }
                if edition := groups[sid].edition:
                    issue_ids.add(edition.issue_id)
                await _lock_evidence(db, sid, sorted(issue_ids))
            locked.append(series)
        for current in await review._groups(db, locked, catalogs):
            if current != groups[current.series.id]:
                raise ValueError("Publication evidence changed while saving.")
            verified.extend(
                field.change
                for record in (current.series, *current.issues)
                for field in record.verified_fields
                if field.change and field.change.code in wanted
            )
        if catalogs.notices.difference(plan.notices):
            raise ValueError("A catalog could not be verified.")
        if len(verified) != len(wanted):
            raise ValueError("Invalid publication selection.")
        await _publish(db, verified)
    return len(verified)


async def _lock_evidence(db: AsyncSession, sid: int, issue_ids: list[int]) -> None:
    for model, condition in (
        (Issue, Issue.id.in_(issue_ids)),
        (SeriesExternalIdentity, SeriesExternalIdentity.series_id == sid),
        (IssueExternalIdentity, IssueExternalIdentity.issue_id.in_(issue_ids)),
        (SeriesMetadataBaseline, SeriesMetadataBaseline.series_id == sid),
        (IssueMetadataBaseline, IssueMetadataBaseline.issue_id.in_(issue_ids)),
        (IssueEdition, IssueEdition.issue_id.in_(issue_ids)),
        (
            PublicationClassification,
            PublicationClassification.series_identity_id.in_(
                select(SeriesExternalIdentity.id).where(SeriesExternalIdentity.series_id == sid)
            )
            | PublicationClassification.issue_identity_id.in_(
                select(IssueExternalIdentity.id).where(
                    IssueExternalIdentity.issue_id.in_(issue_ids)
                )
            ),
        ),
    ):
        await db.execute(select(model.id).where(condition).order_by(model.id).with_for_update())


async def _publish(db: AsyncSession, changes: list[Change]) -> None:
    evidence: dict[tuple[Kind, int], journal.Decisions] = {}
    rows: dict[tuple[Kind, int, str], PublicationClassification] = {}
    for change in changes:
        link_id, external_id, revision = change.identity
        key = change.kind, link_id, change.source
        if key not in rows:
            owner = (
                PublicationClassification.series_identity_id
                if change.kind == Kind.SERIES
                else PublicationClassification.issue_identity_id
            )
            row = await db.scalar(
                select(PublicationClassification)
                .where(owner == link_id, PublicationClassification.source == change.source)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if row is None:
                row = PublicationClassification(
                    **{owner.key: link_id},
                    source=change.source,
                    external_id=external_id,
                    identity_revision=revision,
                    edition_types=[],
                    raw_labels={},
                )
                db.add(row)
            elif row.external_id != external_id or row.identity_revision != revision:
                raise ValueError("The publication identity changed.")
            rows[key] = row
        fill_missing(rows[key], change.values)
        evidence.setdefault((change.kind, change.local_id), []).append(
            {
                "field": change.key,
                "decision": "filled",
                "reason": "classification",
                "new_source": change.source,
            }
        )
    await db.flush()
    await journal.record_changes(
        db,
        "reconcile",
        [journal.Change(kind, local_id, items) for (kind, local_id), items in evidence.items()],
    )
