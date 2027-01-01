"""Persist publication comparisons; derive writes only from freshly verified evidence."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import TypeAdapter
from sqlalchemy import select

from pullbox.models import Issue, Series
from pullbox.models.library import LibraryFile
from pullbox.services import publication_apply
from pullbox.services import publication_reconciliation as review
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.publication_evidence import Catalogs
from pullbox.utilities.models import JobType
from pullbox.utilities.saved_previews import (
    UNAVAILABLE,
    Analysis,
    AnalysisExecutor,
    Order,
    Page,
    Result,
    read_page,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.ext.asyncio import AsyncSession

_GROUP = TypeAdapter(review.Group)


async def _files(db: AsyncSession, ids: list[int], *, lock: bool = False) -> dict[int, str]:
    # Imported publication facts can depend on the registered edition and naming snapshot.
    stmt = (
        select(
            Issue.series_id,
            LibraryFile.id,
            LibraryFile.issue_id,
            LibraryFile.file_path,
            LibraryFile.file_size,
            LibraryFile.file_hash,
            LibraryFile.file_modified_at,
            LibraryFile.naming_snapshot["publication"],
        )
        .join(Issue, Issue.id == LibraryFile.issue_id)
        .where(Issue.series_id.in_(ids))
        .order_by(LibraryFile.id)
    )
    if lock:
        stmt = stmt.with_for_update(of=LibraryFile)
    hashes = {sid: hashlib.sha256() for sid in ids}
    for row in await db.execute(stmt):
        hashes[row.series_id].update(json.dumps(tuple(row), default=str, sort_keys=True).encode())
    return {sid: digest.hexdigest() for sid, digest in hashes.items()}


class PublicationExecutor(AnalysisExecutor):
    async def targets(self, session: AsyncSession, query: str) -> Iterable[int]:
        return (
            await session.scalars(
                select(Series.id)
                .where(Series.title.icontains(query, autoescape=True))
                .order_by(Series.sort_title, Series.id)
            )
        ).all()

    async def analyze(self, session: AsyncSession, targets: list[int]) -> dict[int, dict[str, Any]]:
        series = await session.scalars(
            select(Series).where(Series.id.in_(targets)).order_by(Series.sort_title, Series.id)
        )
        catalogs = await Catalogs.open(session, await read_source_policies(session))
        groups = await review._groups(session, list(series), catalogs)
        files = await _files(session, targets)
        return {g.series.id: self._receipt(g, catalogs, files[g.series.id]) for g in groups}

    @staticmethod
    def _receipt(group: review.Group, catalogs: Catalogs, fingerprint: str) -> dict[str, Any]:
        records = (group.series, *group.issues)
        return {
            "group": _GROUP.dump_python(group, mode="json"),
            "files": fingerprint,
            "notices": sorted(catalogs.notices),
            "ready": any(f.change for r in records for f in r.verified_fields),
            "review": any(r.status in ("Needs review", "Partially verified") for r in records),
            "applied": False,
        }


PUBLICATIONS = Analysis(
    "publications",
    JobType.METADATA_ENRICHMENT,
    "Preview publication details",
    PublicationExecutor,
    "/utilities/reconcile-metadata?publication_run={job_id}#publication-preview",
)
enqueue = PUBLICATIONS.enqueue
latest = PUBLICATIONS.find


@dataclass
class PublicationPage:
    snapshot: Page
    plan: review.Preview
    applied: set[int]
    result: Result
    order: Order

    @property
    def token(self) -> str:
        return self.snapshot.confirmation() if self.plan.ready_codes else ""


async def open_page(
    db: AsyncSession,
    owner: int,
    job_id: str,
    *,
    page: int = 1,
    result: Result = "all",
    order: Order = "asc",
    lock: bool = False,
) -> PublicationPage:
    job = await PUBLICATIONS.find(db, owner, job_id, lock=lock)
    if job is None:
        raise ValueError(UNAVAILABLE)
    snapshot = await read_page(db, job, page, review.PAGE_SIZE, result, order, lock=lock)
    groups = []
    notices: set[str] = set()
    applied: set[int] = set()
    for item in snapshot.rows:
        row = json.loads(item.after_state or "{}")
        group = _GROUP.validate_python(row.get("group"))
        if group.series.id != json.loads(item.before_state or "{}").get("target"):
            raise ValueError(UNAVAILABLE)
        if row["applied"]:
            applied.add(group.series.id)
        notices.update(row["notices"])
        groups.append(group)
    plan = review.Preview(
        tuple(groups),
        snapshot.total,
        page,
        json.loads(job.config)["query"],
        tuple(sorted(notices)),
        frozenset(applied),
    )
    return PublicationPage(snapshot, plan, applied, result, order)


async def apply(
    db: AsyncSession,
    owner: int,
    job_id: str,
    token: str,
    selected: list[str],
    *,
    page: int = 1,
    result: Result = "all",
    order: Order = "asc",
) -> int:
    async with metadata_write_scope(db):
        view = await open_page(db, owner, job_id, page=page, result=result, order=order, lock=True)
        view.snapshot.verify(token, selected, view.plan.ready_codes)
        wanted = set(selected)
        affected = {c.series_id for c in view.plan.changes if c.code in wanted}
        files = await _files(db, sorted(affected), lock=True)
        for group, item in zip(view.plan.groups, view.snapshot.rows, strict=True):
            sid = group.series.id
            if sid not in affected:
                continue
            row = json.loads(item.after_state or "{}")
            if row["files"] != files[sid]:
                raise ValueError(UNAVAILABLE)
            # Keep the original comparison, but don't offer stale sibling fields after Apply.
            row.update(applied=True, ready=False)
            item.after_state = json.dumps(row)
        return await publication_apply.apply_verified(db, view.plan, wanted)
