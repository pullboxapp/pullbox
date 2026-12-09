"""Bounded catalog evidence for reviewing one unnumbered GetComics file."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import or_, select

from pullbox import config
from pullbox.core.edition_evidence import EditionConflictError
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.schemas.metadata_sources import SourceStatus
from pullbox.services.metadata_discovery import MetadataSourceError, MetadataSourceRegistry
from pullbox.services.metadata_sources import load_source_runtime
from pullbox.services.remote_collected_editions import read_remote_edition

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.issue import Issue
    from pullbox.models.series import Series


@dataclass(frozen=True)
class CatalogProof:
    source: MetadataSource
    series_id: str
    issue_id: str
    link_revision: int
    catalog_revision: str
    cross_ids: tuple[ExternalIdentityRef, ...] = ()


class _CatalogConflictError(Exception):
    """Explicit evidence that must not be overridden by a different provider."""


@dataclass(frozen=True, kw_only=True)
class EditionProof(CatalogProof):
    title: str
    isbn: str | None


async def _metron_proof(
    registry: MetadataSourceRegistry, link: SeriesExternalIdentity, year: int
) -> CatalogProof | None:
    source = MetadataSource.METRON_API
    result = await registry.series(source, link.external_id)
    profile = result.data
    if result.status == SourceStatus.INCOMPATIBLE_RESPONSE:
        raise _CatalogConflictError
    if result.status != SourceStatus.OK or not profile:
        return None
    if (
        profile.year_start not in {None, year}
        or profile.status == "continuing"
        or (profile.issue_count is not None and profile.issue_count > 1)
        or profile.series_type in {"annual", "hardcover", "graphic_novel", "tpb", "omnibus"}
    ):
        raise _CatalogConflictError
    if (
        profile.series_type != "one_shot"
        or profile.year_start != year
        or profile.issue_count != 1
        or profile.status != "ended"
    ):
        return None
    members = await registry.issues(source, link.external_id, page=1)
    page = members.data
    if members.status == SourceStatus.INCOMPATIBLE_RESPONSE:
        raise _CatalogConflictError
    if members.status != SourceStatus.OK or not page:
        return None
    if page.total > 1 or len(page.results) > 1:
        raise _CatalogConflictError
    if page.total != 1 or page.truncated or page.next_page is not None or len(page.results) != 1:
        return None
    issue = page.results[0]
    if (
        issue.series_external_id != link.external_id
        or issue.issue_number_text.strip().casefold() not in {"1", "[nn]"}
    ):
        raise _CatalogConflictError
    return CatalogProof(
        source,
        link.external_id,
        issue.external_id,
        link.revision,
        str(registry.runtime[source].policy.revision),
        (*profile.cross_identities, *issue.cross_identities),
    )


async def _ownership_agrees(
    session: AsyncSession,
    series: Series,
    issue: Issue,
    proofs: list[CatalogProof],
    partial_refs: tuple[ExternalIdentityRef, ...] = (),
) -> bool:
    claims: dict[tuple[MetadataEntityKind, IdentityNamespace], str] = {}
    refs = list(partial_refs)
    for proof in proofs:
        ns = proof.source.identity_namespace
        refs.extend(
            (
                ExternalIdentityRef(ns, MetadataEntityKind.SERIES, proof.series_id),
                ExternalIdentityRef(ns, MetadataEntityKind.ISSUE, proof.issue_id),
                *proof.cross_ids,
            )
        )
    for ref in refs:
        if claims.setdefault((ref.entity_kind, ref.namespace), ref.external_id) != ref.external_id:
            return False
    local: Series | Issue
    model: type[SeriesExternalIdentity] | type[IssueExternalIdentity]
    for (kind, namespace), external_id in claims.items():
        if kind == MetadataEntityKind.SERIES:
            owner, model, local = SeriesExternalIdentity.series_id, SeriesExternalIdentity, series
        elif kind == MetadataEntityKind.ISSUE:
            owner, model, local = IssueExternalIdentity.issue_id, IssueExternalIdentity, issue
        else:
            return False
        rows = await session.execute(
            select(owner, model.external_id, model.verification_state).where(
                model.identity_namespace == namespace,
                or_(owner == local.id, model.external_id == external_id),
            )
        )
        if any(
            o != local.id or value != external_id or state != IdentityVerificationState.VERIFIED
            for o, value, state in rows
        ):
            return False
        if namespace == IdentityNamespace.COMICVINE:
            if local.comicvine_id is not None and str(local.comicvine_id) != external_id:
                return False
            ident = int(external_id)
            if ident >= 2**63 or await session.scalar(
                select(type(local).id)
                .where(type(local).comicvine_id == ident, type(local).id != local.id)
                .limit(1)
            ):
                return False
    return True


async def one_shot_catalogs(
    session: AsyncSession,
    series: Series,
    issue: Issue,
    year: int,
    *,
    offer_link: bool,
    collection_binding: str | None = None,
    title: str = "",
) -> tuple[list[CatalogProof], tuple[MetadataSource, ...]]:
    supported = (
        (MetadataSource.GCD_LOCAL, MetadataSource.GCD_API_V2, MetadataSource.METRON_API)
        if collection_binding
        else (MetadataSource.GCD_LOCAL, MetadataSource.METRON_API)
    )
    links = {
        link.identity_namespace: link
        for link in await session.scalars(
            select(SeriesExternalIdentity).where(
                SeriesExternalIdentity.series_id == series.id,
                SeriesExternalIdentity.identity_namespace.in_(
                    [s.identity_namespace for s in supported]
                ),
            )
        )
    }
    if any(
        link.verification_state != IdentityVerificationState.VERIFIED for link in links.values()
    ):
        return [], ()
    gcd_api = bool(collection_binding and config.get_settings().metadata_gcd_api_v2_enabled)
    registry = MetadataSourceRegistry(
        await load_source_runtime(session, gcd_api_enabled=gcd_api), gcd_api_enabled=gcd_api
    )
    choices: list[MetadataSource] = []
    proofs: list[CatalogProof] = []
    partial: list[EditionProof] = []
    partial_refs: list[ExternalIdentityRef] = []
    order = (
        supported
        if collection_binding
        else sorted(supported, key=lambda s: registry.runtime[s].policy.priority)
    )
    for source in order:
        runtime = registry.runtime[source]
        link = links.get(source.identity_namespace)
        if (
            not runtime.policy.enabled
            or runtime.unavailable is not None
            or (not link and not offer_link)
        ):
            continue
        try:
            if source == MetadataSource.GCD_API_V2 and any(
                p.source == MetadataSource.GCD_LOCAL for p in proofs
            ):
                continue
            snapshot = runtime.gcd_snapshot
            catalog = (
                GcdLocalSource(snapshot)
                if source == MetadataSource.GCD_LOCAL and snapshot
                else None
            )
            if not catalog and not runtime.credential:
                continue
            if not link:
                if catalog:
                    await catalog.check()
                choices.append(source)
                continue
            if collection_binding:
                if catalog and snapshot:
                    edition = await catalog.collected_edition_member(
                        link.external_id, year, collection_binding, title
                    )
                    revision = snapshot.sha256
                else:
                    edition = await read_remote_edition(
                        registry, source, link.external_id, title, year, collection_binding
                    )
                    revision = str(runtime.policy.revision)
                if edition and edition.member_id:
                    (proofs if edition.complete else partial).append(
                        EditionProof(
                            source,
                            link.external_id,
                            edition.member_id,
                            link.revision,
                            revision,
                            edition.cross_ids,
                            title=edition.title,
                            isbn=edition.isbn,
                        )
                    )
                elif edition:
                    partial_refs.extend(edition.cross_ids)
                continue
            if catalog and snapshot:
                member = await catalog.one_shot_issue(link.external_id, year)
                if member:
                    if member[1].strip().casefold() not in {"1", "[nn]"}:
                        return [], ()
                    proofs.append(
                        CatalogProof(
                            source, link.external_id, member[0], link.revision, snapshot.sha256
                        )
                    )
                elif MetadataSource.METRON_API.identity_namespace in links:
                    # Missing GCD format is not a veto; positive disagreement about the volume is.
                    profile = (await catalog.series(link.external_id)).data
                    if profile and (
                        profile.year_start not in {None, year}
                        or profile.status == "continuing"
                        or (profile.issue_count is not None and profile.issue_count > 1)
                    ):
                        return [], ()
            elif runtime.credential:
                proof = await _metron_proof(registry, link, year)
                if proof:
                    proofs.append(proof)
        except MetadataSourceError:
            continue
        except (_CatalogConflictError, EditionConflictError):
            return [], ()
    evidence = [*proofs, *partial]
    if (
        len(
            {
                item.isbn.replace("-", "").replace(" ", "").upper()
                for item in evidence
                if isinstance(item, EditionProof) and item.isbn
            }
        )
        > 1
    ):
        return [], ()
    if (evidence or partial_refs) and not await _ownership_agrees(
        session, series, issue, evidence, tuple(partial_refs)
    ):
        return [], ()
    return proofs, tuple(choices)
