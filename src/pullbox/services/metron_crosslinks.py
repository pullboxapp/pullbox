"""Attach explicit Metron mappings, never guesses based on issue designations."""

from collections.abc import Iterable, Sequence
from uuid import uuid4

from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession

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
from pullbox.schemas.metadata_sources import ProviderIssueRead, SourceStatus
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_identity_attachment import attach_verified_identities

_TARGETS = {IdentityNamespace.COMICVINE, IdentityNamespace.GCD}
_SAVED_LINKS = TypeAdapter(tuple[ExternalIdentityRef, ...])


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
