"""Check path hints against independent local owners, without creating links."""

from __future__ import annotations

from collections import defaultdict
from itertools import batched
from typing import TYPE_CHECKING

from sqlalchemy import select, tuple_

from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.naming_identity import NamingIds, naming_ids
from pullbox.models.issue import Issue
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.series import Series
from pullbox.services.locg_editions import linked_editions

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession

SERIES = MetadataEntityKind.SERIES
ISSUE = MetadataEntityKind.ISSUE
CV = IdentityNamespace.COMICVINE
LOCG = IdentityNamespace.LOCG


def path_ids(path: Path) -> NamingIds:
    return naming_ids(path.parent.name, path.name)


class NamingIndex:
    """Batch-scoped owners. An edition's LOCG parent is not a unique series key."""

    def __init__(self) -> None:
        self.owners: dict[ExternalIdentityRef, set[int]] = defaultdict(set)
        self.saved: dict[tuple[MetadataEntityKind, int], set[ExternalIdentityRef]] = defaultdict(
            set
        )
        self.parents: dict[int, str] = {}

    def add(self, ref: ExternalIdentityRef, owner: int) -> None:
        self.owners[ref].add(owner)
        self.saved[ref.entity_kind, owner].add(ref)

    def series_owners(self, ids: NamingIds) -> set[int]:
        # A standalone edition and its regular series can share the parent.
        return {
            owner
            for ref in ids.series
            if ref.namespace != LOCG
            for owner in self.owners.get(ref, ())
        }

    def issue_tags(
        self,
        ids: NamingIds,
        sid: int | None,
        series_cv: int | None = None,
    ) -> tuple[ExternalIdentityRef, ...]:
        """A repeated series tag cannot choose an issue with the same number."""
        if not ids.file:
            return ()
        series = set(ids.series)
        if sid:
            series.update(self.saved.get((SERIES, sid), ()))
            if parent := self.parents.get(sid):
                series.add(ExternalIdentityRef(LOCG, SERIES, parent))
        if series_cv and series_cv > 0:
            series.add(ExternalIdentityRef(CV, SERIES, str(series_cv)))
        return tuple(
            ref
            for ref in ids.file
            if ExternalIdentityRef(ref.namespace, SERIES, ref.external_id) not in series
        )

    def conflict(
        self,
        ids: NamingIds,
        sid: int | None,
        iid: int | None = None,
        *,
        series_cv: int | None = None,
        issue_cv: int | None = None,
        evidence: Iterable[ExternalIdentityRef] = (),
    ) -> str | None:
        if not (ids.series or ids.file):
            return None
        known = set(evidence)
        if sid:
            known.update(self.saved.get((SERIES, sid), ()))
            if parent := self.parents.get(sid):
                known.add(ExternalIdentityRef(LOCG, SERIES, parent))
        if iid:
            known.update(self.saved.get((ISSUE, iid), ()))
        for kind, cv_id in ((SERIES, series_cv), (ISSUE, issue_cv)):
            if cv_id and cv_id > 0:
                known.add(ExternalIdentityRef(CV, kind, str(cv_id)))
        for ref in (*ids.series, *self.issue_tags(ids, sid, series_cv)):
            ns, kind, value = ref.namespace, ref.entity_kind, ref.external_id
            if kind == ISSUE and ExternalIdentityRef(ns, SERIES, value) in known:
                # Only embedded metadata identified this tag as a series.
                continue
            owner = sid if kind == SERIES else iid
            others = self.owners.get(ref, set())
            if kind == SERIES and ns == LOCG:
                others = set()
            if (owner and others - {owner}) or any(
                r.namespace == ns and r.entity_kind == kind and r != ref for r in known
            ):
                return (
                    f"The {ns.value.upper()} {kind.value} ID {value} in the path disagrees with "
                    "another ID or the selected library record. Review the folder and filename."
                )
            known.add(ref)
        return None


async def naming_index(
    db: AsyncSession,
    hints: Iterable[NamingIds],
    *,
    series_ids: Iterable[int] = (),
    issue_ids: Iterable[int] = (),
) -> NamingIndex:
    """Read only relevant provider keys and selected rows, in bounded batches."""
    index = NamingIndex()
    refs = {ref for ids in hints for ref in (*ids.series, *ids.file)}
    if not refs:
        return index
    selected_series = set(series_ids)
    if any(r.namespace == LOCG for r in refs):
        for batch in batched(selected_series, 300):
            for sid, edition in (await linked_editions(db, batch)).items():
                index.parents[sid] = edition.parent_id
    for kind, model, entity, owner, selected in (
        (SERIES, SeriesExternalIdentity, Series, SeriesExternalIdentity.series_id, selected_series),
        (ISSUE, IssueExternalIdentity, Issue, IssueExternalIdentity.issue_id, set(issue_ids)),
    ):
        keys = {(r.namespace, r.external_id) for r in refs if r.entity_kind == kind}
        if not keys and kind == ISSUE:
            continue
        stmt = (
            select(owner, model.identity_namespace, model.external_id, entity.comicvine_id)
            .join_from(model, entity, owner == entity.id)
            .where(model.verification_state == IdentityVerificationState.VERIFIED)
        )
        filters = [owner.in_(batch) for batch in batched(selected, 300)]
        filters.extend(
            tuple_(model.identity_namespace, model.external_id).in_(batch)
            for batch in batched(keys, 250)
        )
        for condition in filters:
            for local_id, namespace, value, legacy in await db.execute(stmt.where(condition)):
                if namespace != CV or not legacy or str(legacy) == value:
                    index.add(ExternalIdentityRef(namespace, kind, value), local_id)
        cv = {int(value) for ns, value in keys if ns == CV and int(value) <= 2147483647}
        if cv or (kind == SERIES and any(r.namespace == CV for r in refs)):
            for column, values in ((entity.comicvine_id, cv), (entity.id, selected)):
                for batch in batched(values, 300):
                    for local_id, legacy in await db.execute(
                        select(entity.id, entity.comicvine_id).where(column.in_(batch))
                    ):
                        if legacy and legacy > 0:
                            index.add(ExternalIdentityRef(CV, kind, str(legacy)), local_id)
    return index


async def path_conflict(
    db: AsyncSession,
    path: Path,
    sid: int,
    iid: int | None,
    evidence: Iterable[ExternalIdentityRef] = (),
) -> str | None:
    ids = path_ids(path)
    index = await naming_index(db, [ids], series_ids=[sid], issue_ids=[iid] if iid else [])
    return index.conflict(ids, sid, iid, evidence=evidence)
