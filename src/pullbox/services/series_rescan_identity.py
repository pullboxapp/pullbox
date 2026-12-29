"""Series-scoped, read-only evidence for folder discovery and registration."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.publisher_names import PublisherNames, key
from pullbox.core.publisher_relationships import PAIRS, is_brand_label, is_imprint_label
from pullbox.models.issue import Issue, IssueCoverBrand
from pullbox.models.publisher import Imprint
from pullbox.models.series import Series
from pullbox.services.manual_import_identity import VerifiedIdentities, verified_identities
from pullbox.services.naming_identity import path_conflict
from pullbox.services.search_targets import (
    IssueSearchTarget,
    search_target_statement,
    search_targets_from_rows,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.source_metadata import SourceMetadata
    from pullbox.services.archive_metadata_reconciliation import ArchiveMetadataReconciliation


def rescan_claims(
    data: ArchiveMetadataReconciliation | None, metadata: SourceMetadata, index: VerifiedIdentities
) -> tuple[ExternalIdentityRef, ...]:
    refs = dict.fromkeys(e.identity for e in data.evidence) if data else {}
    for kind, cv_id in (
        (MetadataEntityKind.SERIES, metadata.comicvine_series_id),
        (MetadataEntityKind.ISSUE, metadata.comicvine_issue_id),
    ):
        if cv_id:
            refs[ExternalIdentityRef(IdentityNamespace.COMICVINE, kind, str(cv_id))] = None
    # LOCG also assigns IDs to variants. Only a known canonical issue ID
    # can corroborate ownership; never create a link from a release reference.
    if data and (metron := data.metroninfo.metron):
        for release in metron.release_references:
            ref = ExternalIdentityRef(
                IdentityNamespace.LOCG, MetadataEntityKind.ISSUE, release.external_id
            )
            if ref in index.owners:
                refs[ref] = None
    return tuple(refs)


def _publisher_names(
    target: IssueSearchTarget, imprint: str | None, brands: tuple[str, ...]
) -> PublisherNames:
    """An imprint printed on this comic is not a global alias of its publisher."""
    names = target.publisher_names
    publisher = target.publisher
    if not publisher or not (imprint or brands):
        return names
    aliases = dict(names.aliases)
    if imprint:
        aliases[key(imprint)] = publisher
    for pair in PAIRS.values():
        if is_imprint_label(names, publisher, imprint or "", pair.comicvine) or is_brand_label(
            publisher, brands, pair.comicvine
        ):
            aliases[key(pair.comicvine)] = publisher
    return PublisherNames(aliases)


async def rescan_targets(
    session: AsyncSession, series: Series | int, *, issue_id: int | None = None
) -> dict[int, IssueSearchTarget]:
    scope = [Issue.series_id == (series.id if isinstance(series, Series) else series)]
    if issue_id is not None:
        scope.append(Issue.id == issue_id)
    rows = (
        await session.execute(
            search_target_statement()
            .add_columns(Imprint.name.label("imprint"))
            .outerjoin(
                Imprint,
                (Imprint.id == func.coalesce(Issue.imprint_id, Series.imprint_id))
                & (Imprint.publisher_id == Series.publisher_id),
            )
            .where(*scope)
        )
    ).all()
    brands: dict[int, list[str]] = {}
    for iid, name in await session.execute(
        select(IssueCoverBrand.issue_id, IssueCoverBrand.name)
        .join(Issue, Issue.id == IssueCoverBrand.issue_id)
        .where(*scope)
    ):
        brands.setdefault(iid, []).append(name)
    targets = await search_targets_from_rows(session, rows)
    return {
        t.issue_id: replace(
            t, publisher_names=_publisher_names(t, row.imprint, tuple(brands.get(t.issue_id, ())))
        )
        for t, row in zip(targets, rows, strict=True)
    }


def select_issue(
    context: dict[str, Any],
    registered: dict[str, Any] | None,
    refs: tuple[ExternalIdentityRef, ...],
    number: str | None,
    cv_id: int | None,
) -> dict[str, Any]:
    """Never use a number to break a tie between conflicting verified identities."""
    index: VerifiedIdentities = context["identities"]
    issues: list[dict[str, Any]] = context["issues"]
    owners = {
        index.owners[ref]
        for ref in refs
        if ref.entity_kind is MetadataEntityKind.ISSUE and ref in index.owners
    }
    if registered:
        if owners - {registered["issue_id"]}:
            raise ValueError("The provider ID identifies a different registered issue.")
        owners.add(registered["issue_id"])
    if owners:
        candidates = [i for i in issues if i["id"] in owners]
    elif cv_id:
        candidates = [i for i in issues if i["cv_id"] == cv_id]
    else:
        wanted = normalize_issue_number_text(number or "")
        candidates = []
        for issue in issues:
            target: IssueSearchTarget = issue["target"]
            if wanted and (
                normalize_issue_number_text(target.effective_issue_number_text) == wanted
                or (
                    target.verified_alternative
                    and target.alternative_number
                    and normalize_issue_number_text(target.alternative_number) == wanted
                )
            ):
                candidates.append(issue)
    if len(candidates) != 1:
        raise ValueError("No unique issue in this series matches the file's local identity.")
    return candidates[0]


def record_claims(
    item: dict[str, Any],
    index: VerifiedIdentities,
    target: IssueSearchTarget,
    refs: tuple[ExternalIdentityRef, ...],
) -> bool:
    matched = index.check(target.series_id, target.issue_id, refs)
    if refs:
        item["identity_claims"] = [
            (ref.namespace.value, ref.entity_kind.value, ref.external_id, ref in matched)
            for ref in refs
        ]
    return any(ref.entity_kind is MetadataEntityKind.ISSUE for ref in matched)


async def claims_still_valid(session: AsyncSession, issue: Issue, item: dict[str, Any]) -> bool:
    """Check foreign owners too, without copying the whole library into a rescan job."""
    claims = (*item.get("identity_claims", ()), *item.get("verified_name_claims", ()))
    refs = tuple(
        ExternalIdentityRef(IdentityNamespace(ns), MetadataEntityKind(kind), value)
        for ns, kind, value, _ in claims
    )
    if item.get("file_path") and await path_conflict(
        session,
        Path(item["file_path"]),
        issue.series_id,
        issue.id,
        refs,
    ):
        return False
    if not claims:
        return True
    current = await verified_identities(session, issue.series_id, issue_id=issue.id, refs=refs)
    matched = current.check(issue.series_id, issue.id, refs)
    return all(not claim[3] or ref in matched for ref, claim in zip(refs, claims, strict=True))
