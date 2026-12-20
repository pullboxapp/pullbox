"""Attach explicit Metron mappings, never guesses based on issue designations."""

from collections.abc import Iterable, Sequence
from uuid import uuid4

from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.issue_barcodes import exact_cover_code
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import (
    ExactIdentityEvidence,
    ExternalIdentityRef,
    IdentityEvidenceKind,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.core.metadata_identity_events import IdentityEventEvidence, IdentityEventRequest
from pullbox.core.metadata_identity_state import (
    IdentityVerificationAction,
    IdentityVerificationState,
)
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.schemas.metadata_sources import ProviderIssueRead, SourceCapability, SourceStatus
from pullbox.services.gcd_variants import cached_cover_family
from pullbox.services.issue_upc_matching import catalog_codes, issue_code
from pullbox.services.metadata_assembly import MetadataAssemblyError
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_identity_attachment import attach_verified_identities

_TARGETS = {IdentityNamespace.COMICVINE, IdentityNamespace.GCD}
_SAVED_LINKS = TypeAdapter(tuple[ExternalIdentityRef, ...])


class IssueCrossReferenceConflictError(MetadataAssemblyError):
    """A provider's issue reference contradicts a verified issue link."""


async def _points_to_variant(
    reader: MetadataSourceRegistry,
    metron: ProviderIssueRead,
    base: str,
    variant: str,
    series: str,
    number: str,
    library_upc: str | None,
) -> bool:
    code = issue_code(metron)
    if (
        not code
        or catalog_codes([metron])[code] != 1
        or exact_cover_code(library_upc) not in (None, code)
    ):
        return False
    source = MetadataSource.GCD_LOCAL
    gcd = None
    if reader.source_availability(source, SourceCapability.ISSUE_DETAILS) is None:
        result = await reader.issue(source, base)
        if result.status is SourceStatus.OK:
            gcd = result.data
    if gcd is None:
        gcd = await cached_cover_family(reader, series, base, number)
    if (
        not gcd
        or gcd.identity_namespace is not IdentityNamespace.GCD
        or gcd.external_id != base
        or gcd.series_external_id != series
        or issue_code(gcd) != code
        or catalog_codes([gcd])[code] != 1
    ):
        return False
    try:
        if normalize_issue_number_text(gcd.issue_number_text) != number:
            return False
    except ValueError:
        return False
    # Both GCD adapters restrict this collection to direct children of the exact
    # base in the same series. A matching label or an unrelated barcode isn't proof.
    targets = [c for c in gcd.alternate_covers if c.external_id == variant]
    return len(targets) == 1 and exact_cover_code(targets[0].barcode) not in (None, code)


async def reconcile_issue_references(
    reader: MetadataSourceRegistry,
    candidate: ProviderIssueRead,
    identities: Sequence[ExternalIdentityRef],
    parents: Sequence[ExternalIdentityRef],
    number: str | None,
    library_upc: str | None,
) -> ProviderIssueRead:
    """Filter a proven cover-only hint on a copy, never change a native identity."""
    if candidate.source is not MetadataSource.METRON_API or not candidate.cross_identities:
        return candidate
    known = {r.namespace: r.external_id for r in identities}
    parent = {r.namespace: r.external_id for r in parents}
    for ref in candidate.cross_identities:
        linked = known.get(ref.namespace)
        if not linked or ref.external_id == linked or ref.namespace not in _TARGETS:
            continue
        gcd = ref.namespace is IdentityNamespace.GCD
        series = parent.get(IdentityNamespace.GCD)
        if (
            gcd
            and series
            and number
            and ref.entity_kind is MetadataEntityKind.ISSUE
            and candidate.identity_namespace is IdentityNamespace.METRON
            and candidate.external_id == known.get(IdentityNamespace.METRON)
            and candidate.series_external_id == parent.get(IdentityNamespace.METRON)
            and normalize_issue_number_text(candidate.issue_number_text) == number
            and await _points_to_variant(
                reader, candidate, linked, ref.external_id, series, number, library_upc
            )
        ):
            candidate = candidate.model_copy(
                update={"cross_identities": [r for r in candidate.cross_identities if r != ref]}
            )
            continue
        provider = "GCD" if gcd else "Comic Vine"
        raise IssueCrossReferenceConflictError(
            f"Metron issue {candidate.external_id} references {provider} issue {ref.external_id}, "
            f"but this issue is linked to {provider} {linked}. Review the provider links and "
            "cover before retrying. No links were changed."
        )
    return candidate


def saved_links(
    source: MetadataSource, evidence: dict[str, object]
) -> tuple[ExternalIdentityRef, ...]:
    if source is not MetadataSource.METRON_API:
        return ()
    return _SAVED_LINKS.validate_python(evidence.get("additional_links", ()))


def with_verified_links(
    snapshot: MetadataSnapshot, additions: tuple[ExternalIdentityRef, ...]
) -> MetadataSnapshot:
    verified = tuple(ref for ref in additions if ref.entity_kind is snapshot.entity_kind)
    if not verified:
        return snapshot
    return snapshot.model_copy(
        update={
            "identities": (*snapshot.identities, *verified),
            "observed_identities": tuple(
                ref for ref in snapshot.observed_identities if ref not in verified
            ),
        }
    )


def new_links(
    refs: Sequence[ExternalIdentityRef],
    kind: MetadataEntityKind,
    claims: Iterable[tuple[str, str, str, int]],
) -> tuple[ExternalIdentityRef, ...]:
    existing = list(claims)
    additions = []
    for ref in refs:
        if ref.namespace not in _TARGETS or ref.entity_kind is not kind:
            raise ValueError("Metron returned an invalid provider link. Review the match.")
        for namespace, external_id, state, _ in existing:
            if namespace != ref.namespace:
                continue
            if external_id != ref.external_id:
                raise ValueError(
                    f"Metron identifies a different {kind.value} than your existing match. "
                    "Check the provider links before retrying."
                )
            if state not in {"verified", "legacy"}:
                raise ValueError(
                    f"The existing {kind.value} link requires review. "
                    "Check the provider links before retrying."
                )
        if not any(ns == ref.namespace and state == "verified" for ns, _, state, _ in existing):
            additions.append(ref)
    return tuple(additions)


def new_links_from_claims(
    refs: Sequence[ExternalIdentityRef],
    kind: MetadataEntityKind,
    claims: Sequence[tuple[ExternalIdentityRef, IdentityVerificationState | None, int]],
) -> tuple[ExternalIdentityRef, ...]:
    return new_links(
        refs,
        kind,
        (
            (ref.namespace.value, ref.external_id, str(state), revision)
            for ref, state, revision in claims
        ),
    )


async def issue_links(
    registry: MetadataSourceRegistry,
    candidate: ProviderIssueRead,
    parents: Sequence[tuple[ExternalIdentityRef, IdentityVerificationState | None, int]],
    claims: Iterable[tuple[str, str, str, int]],
    *,
    excluded_parents: frozenset[ExternalIdentityRef] = frozenset(),
) -> tuple[ExternalIdentityRef, ...]:
    if candidate.source is not MetadataSource.METRON_API:
        return ()
    issues = new_links(candidate.cross_identities, MetadataEntityKind.ISSUE, claims)
    if not issues:
        return ()
    native = ExternalIdentityRef(
        IdentityNamespace.METRON, MetadataEntityKind.SERIES, candidate.series_external_id
    )
    if not any(
        ref == native and state is IdentityVerificationState.VERIFIED for ref, state, _ in parents
    ):
        raise ValueError("The Metron issue belongs to a different series.")
    # The issue response contains foreign issue IDs, not their series IDs.
    # Read the matching Metron parent outside the write lock, once per preview.
    result = await registry.series(candidate.source, native.external_id)
    profile = result.data
    if result.status is not SourceStatus.OK or not profile:
        return ()
    if (
        profile.source is not candidate.source
        or profile.identity_namespace is not native.namespace
        or profile.external_id != native.external_id
    ):
        raise ValueError("Metron returned a different series. Review the match.")
    active = [r for r in profile.cross_identities if r not in excluded_parents]
    series = new_links_from_claims(active, MetadataEntityKind.SERIES, parents)
    paired = {ref.namespace for ref in active}
    return (*series, *(ref for ref in issues if ref.namespace in paired))


def crosslink_request(
    ref: ExternalIdentityRef,
    local_id: int,
    metron_id: str,
    revision: str,
    *,
    parent: ExternalIdentityRef | None = None,
) -> IdentityEventRequest:
    if ref.namespace not in _TARGETS or ref.entity_kind not in {
        MetadataEntityKind.SERIES,
        MetadataEntityKind.ISSUE,
    }:
        raise ValueError("Invalid Metron cross-provider identity.")
    return IdentityEventRequest(
        uuid4(),
        local_id,
        IdentityVerificationAction.VERIFY,
        IdentityEventEvidence(
            ExactIdentityEvidence(
                ref, IdentityEvidenceKind.PROVIDER_CROSSWALK, MetadataSource.METRON_API
            ),
            revision,
            source_identity=ExternalIdentityRef(
                IdentityNamespace.METRON, ref.entity_kind, metron_id
            ),
            parent_identity=parent,
        ),
    )


async def attach_links(
    session: AsyncSession,
    links: tuple[ExternalIdentityRef, ...],
    revision: str,
    series_id: int,
    metron_series_id: str,
    *,
    parents: Sequence[ExternalIdentityRef] = (),
    issue_id: int | None = None,
    metron_issue_id: str | None = None,
) -> None:
    series = [ref for ref in links if ref.entity_kind is MetadataEntityKind.SERIES]
    by_namespace = {ref.namespace: ref for ref in (*parents, *series)}
    requests = [crosslink_request(ref, series_id, metron_series_id, revision) for ref in series]
    for ref in links:
        if ref.entity_kind is MetadataEntityKind.ISSUE:
            if not issue_id or not metron_issue_id or ref.namespace not in by_namespace:
                raise ValueError("The additional issue link requires a verified series match.")
            requests.append(
                crosslink_request(
                    ref, issue_id, metron_issue_id, revision, parent=by_namespace[ref.namespace]
                )
            )
    await attach_verified_identities(session, requests, require_current_ownership=True)
