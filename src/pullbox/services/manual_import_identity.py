"""Read-only, exact provider identity checks for operator-selected issue files."""

from __future__ import annotations

import asyncio
from itertools import batched
from typing import TYPE_CHECKING

from sqlalchemy import String, cast, or_, select, tuple_

from pullbox.core.archive import ArchiveError
from pullbox.core.archive_format import ARCHIVE_SUFFIXES, archive_format
from pullbox.core.archive_metadata import MAX_METADATA_BYTES, read_archive_metadata
from pullbox.core.file_safety import get_archive_size_limit_bytes
from pullbox.core.library_file_ownership import build_file_identity_signature
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models.issue import Issue
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.series import Series
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.services.naming_identity import NamingIndex, naming_index, path_ids

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession


class ManualIssueImportError(Exception):
    """Validation failure shared by the preview, import request and background job."""

    def __init__(
        self, *, status_code: int, detail: str, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.headers = headers


class ManualIssueIdentityConflictError(ManualIssueImportError):
    def __init__(self, detail: str, linked_issue_id: int | None) -> None:
        self.linked_issue_id = linked_issue_id
        headers = {"X-Pullbox-Import-Recovery": "choose-file"}
        if linked_issue_id is not None:
            headers["X-Pullbox-Linked-Issue-Id"] = str(linked_issue_id)
        super().__init__(status_code=409, detail=detail, headers=headers)


def identity_conflict(
    ref: ExternalIdentityRef, selected_external_id: str | None, other_issue_id: int | None
) -> ManualIssueIdentityConflictError:
    label = {"gcd": "GCD", "metron": "Metron", "comicvine": "ComicVine", "locg": "LOCG"}[
        ref.namespace
    ]
    kind = ref.entity_kind.value
    reason = (
        f"the selected {kind} has verified ID {selected_external_id}."
        if selected_external_id is not None
        else f"this ID is verified on a different library {kind}."
    )
    action = "Choose another file for this issue."
    if other_issue_id is not None:
        action = "View the library issue linked to this ID, or choose another file."
    return ManualIssueIdentityConflictError(
        linked_issue_id=other_issue_id,
        detail=(
            f"This file has {label} {kind} ID {ref.external_id}; {reason} "
            f"{action} No file was changed."
        ),
    )


def _claims(
    path: Path, kind: str, limit: int, signature: dict[str, int | str]
) -> tuple[ExternalIdentityRef, ...]:
    refs: tuple[ExternalIdentityRef, ...] = ()
    if kind != "pdf":
        try:
            files = read_archive_metadata(path, kind, max_solid_scan_bytes=limit)
        except ArchiveError:
            # No readable ID is not proof of a mismatch. Archive safety and the
            # paired writer still perform their own checks; this is not approval.
            pass
        else:
            refs = tuple(
                dict.fromkeys(item.identity for item in reconcile_archive_metadata(files).evidence)
            )
    require_same_manual_source(path, signature)
    return refs


def require_same_manual_source(path: Path, expected: dict[str, int | str]) -> None:
    if build_file_identity_signature(path) != expected:
        raise ManualIssueImportError(
            status_code=409, detail="The selected file changed. Select it again before importing."
        )


async def check_manual_import_identity(
    session: AsyncSession, issue: Issue, source: Path
) -> dict[str, int | str] | None:
    """Neither unknown IDs nor descriptive differences establish an identity conflict."""
    if source.suffix.lower() not in ARCHIVE_SUFFIXES:
        return None
    signature, archive_kind = await asyncio.to_thread(
        lambda: (build_file_identity_signature(source), archive_format(source))
    )
    limit = (
        await get_archive_size_limit_bytes(session)
        if archive_kind in {"cb7", "cbr"}
        else MAX_METADATA_BYTES
    )
    refs = await asyncio.to_thread(_claims, source, archive_kind, limit, signature)
    await check_identity_claims(session, issue, refs)
    ids = path_ids(source)
    if not (ids.series or ids.file):
        return signature
    index = await naming_index(session, [ids], series_ids=[issue.series_id], issue_ids=[issue.id])
    if reason := index.conflict(ids, issue.series_id, issue.id, evidence=refs):
        raise ManualIssueIdentityConflictError(reason, None)
    return signature


class VerifiedIdentities:
    """An in-memory index of confirmed links, never inferred from file metadata."""

    def __init__(self) -> None:
        self.owners: dict[ExternalIdentityRef, int] = {}
        self.names = NamingIndex()
        self.saved: dict[tuple[MetadataEntityKind, int, IdentityNamespace], str] = {}

    def check(
        self, series_id: int, issue_id: int, refs: tuple[ExternalIdentityRef, ...]
    ) -> set[ExternalIdentityRef]:
        matched = set()
        for ref in refs:
            kind = ref.entity_kind
            if kind not in {MetadataEntityKind.ISSUE, MetadataEntityKind.SERIES}:
                continue
            selected = issue_id if kind is MetadataEntityKind.ISSUE else series_id
            current = self.saved.get((kind, selected, ref.namespace))
            owner = self.owners.get(ref)
            if owner not in (None, selected) or current not in (None, ref.external_id):
                raise identity_conflict(
                    ref, current, owner if kind is MetadataEntityKind.ISSUE else None
                )
            if current == ref.external_id:
                matched.add(ref)
        return matched


async def verified_identities(
    session: AsyncSession,
    series_id: int,
    *,
    issue_id: int | None = None,
    refs: tuple[ExternalIdentityRef, ...] = (),
) -> VerifiedIdentities:
    """Batch one series for discovery, or recheck one issue and all competing owners."""
    index = VerifiedIdentities()
    for kind in (MetadataEntityKind.ISSUE, MetadataEntityKind.SERIES):
        claims = [ref for ref in refs if ref.entity_kind is kind]
        if issue_id is not None and not claims:
            continue
        model = (
            IssueExternalIdentity if kind is MetadataEntityKind.ISSUE else SeriesExternalIdentity
        )
        entity = Issue if kind is MetadataEntityKind.ISSUE else Series
        owner = (
            IssueExternalIdentity.issue_id
            if kind is MetadataEntityKind.ISSUE
            else SeriesExternalIdentity.series_id
        )
        stmt = (
            select(owner, model.identity_namespace, model.external_id)
            .join_from(model, entity, owner == entity.id)
            .where(
                model.verification_state == IdentityVerificationState.VERIFIED,
                or_(
                    model.identity_namespace != IdentityNamespace.COMICVINE,
                    entity.comicvine_id.is_(None),
                    cast(entity.comicvine_id, String) == model.external_id,
                ),
            )
        )
        if issue_id is None:
            scope = Issue.series_id if kind is MetadataEntityKind.ISSUE else Series.id
            queries = [stmt.where(scope == series_id)]
        else:
            selected = issue_id if kind is MetadataEntityKind.ISSUE else series_id
            queries = [
                stmt.where(
                    or_(
                        owner == selected,
                        tuple_(model.identity_namespace, model.external_id).in_(
                            [(ref.namespace, ref.external_id) for ref in batch]
                        ),
                    )
                )
                for batch in batched(claims, 200)
            ]
        for query in queries:
            for local_id, namespace, external_id in await session.execute(query):
                ref = ExternalIdentityRef(namespace, kind, external_id)
                index.owners[ref] = local_id
                if issue_id is None:
                    index.names.add(ref, local_id)
                index.saved[kind, local_id, namespace] = external_id
    return index


async def check_identity_claims(
    session: AsyncSession, issue: Issue, refs: tuple[ExternalIdentityRef, ...]
) -> set[MetadataEntityKind]:
    """Reject conflicting verified owners and report only positively matched claims."""
    if not refs:
        return set()
    index = await verified_identities(session, issue.series_id, issue_id=issue.id, refs=refs)
    return {ref.entity_kind for ref in index.check(issue.series_id, issue.id, refs)}
