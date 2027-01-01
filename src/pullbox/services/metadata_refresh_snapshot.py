"""Read-only refresh cascade; callers revalidate ownership before applying a snapshot."""

import asyncio
from collections.abc import Sequence
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from pullbox.core.featured_names import APPEARANCE_GROUP
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.core.metadata_scheduling import ordered_reads
from pullbox.core.publisher_names import PublisherNames
from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues, field_domain
from pullbox.schemas.metadata_sources import (
    MetadataFetch,
    ProviderIssueRead,
    ProviderSeriesRead,
    ProviderStoryArcRead,
    SourceCapability,
    SourceOutcome,
    SourcePolicyRead,
    SourceStatus,
)
from pullbox.services.gcd_edition_fallback import MissingEditionEvidenceError
from pullbox.services.gcd_unnumbered import (
    EditionWitness,
    ReviewedEdition,
    is_gcd_unnumbered,
    needs_edition_check,
    verify_standalone_issue,
)
from pullbox.services.metadata_acceptance import SERIES_SUPPLEMENTAL as SUPPLEMENTAL_SERIES_FIELDS
from pullbox.services.metadata_assembly import (
    RATING_SOURCES,
    FieldPriority,
    FieldRank,
    MetadataAssemblyError,
    MetadataCandidate,
    assemble_metadata,
    missing_metadata_value,
)
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_publication_refresh import (
    ISSUE_PUBLICATION,
    SERIES_PUBLICATION,
    offers_publication_field,
)
from pullbox.services.metron_crosslinks import reconcile_issue_references


class MetadataRefreshSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)
    snapshot: MetadataSnapshot
    outcomes: tuple[SourceOutcome, ...]
    revisions: dict[MetadataSource, int]
    candidates: tuple[MetadataCandidate, ...] = ()
    offers: dict[str, dict[str, int]] = Field(default_factory=dict, exclude=True)


def can_supply_issue_field(source: MetadataSource, field: str) -> bool:
    if field == "content_rating":
        return source in RATING_SOURCES
    if field in APPEARANCE_GROUP:
        # The local CV catalog omits cast. GCD API story text mixes people and groups.
        if source == MetadataSource.GCD_LOCAL:
            return field != "locations"
        if source == MetadataSource.COMICVINE_API:
            return field != "universes"
        return source == MetadataSource.METRON_API
    return True


async def fetch_metadata_snapshot(
    registry: MetadataSourceRegistry,
    kind: MetadataEntityKind,
    identities: Sequence[ExternalIdentityRef],
    *,
    now: datetime,
    requested_fields: frozenset[str],
    current: MetadataValues | None = None,
    previous: MetadataSnapshot | None = None,
    overrides: frozenset[str] = frozenset(),
    replace_managed: bool = False,
    parent_identities: Sequence[ExternalIdentityRef] = (),
    initial_candidates: Sequence[MetadataCandidate] = (),
    reviewed_issue_year: int | None = None,
    edition_witnesses: tuple[EditionWitness, ...] = (),
    gcd_edition: ReviewedEdition | None = None,
    include_issue_contents: bool = False,
    supplemental_only: bool = False,
    edition_evidence: bool = False,
    ranking: Sequence[SourcePolicyRead] = (),
    publisher_names: PublisherNames | None = None,
    cache_first: bool = False,
    only_sources: frozenset[str] | None = None,
    excluded_crosslinks: frozenset[ExternalIdentityRef] = frozenset(),
) -> MetadataRefreshSnapshot:
    """Fetch only attached identities and stop each domain at its first usable value.

    No writes, searches, identity attachment, file operations or catalog membership
    changes occur here. A success is evidence for a later revision-checked write,
    not permission to apply metadata after ownership/configuration has changed.
    """
    fields = {
        MetadataEntityKind.SERIES: ProviderSeriesRead.model_fields.keys()
        | SERIES_PUBLICATION
        | SUPPLEMENTAL_SERIES_FIELDS,
        MetadataEntityKind.ISSUE: ProviderIssueRead.model_fields.keys()
        | set(APPEARANCE_GROUP)
        | ISSUE_PUBLICATION,
        MetadataEntityKind.STORY_ARC: ProviderStoryArcRead.model_fields.keys(),
    }[kind]
    if (
        not requested_fields and not (supplemental_only and kind is MetadataEntityKind.ISSUE)
    ) or requested_fields - (fields & MetadataValues.model_fields.keys()):
        raise ValueError("Choose supported metadata fields for this entity kind.")
    # Refresh must not mistake a fresh preview cache entry for an upstream check.
    reader = MetadataSourceRegistry(
        list(registry.runtime.values()),
        factories=registry.factories,
        gcd_api_enabled=registry.gcd_api_enabled,
        per_source_timeout=registry.per_source_timeout,
        total_timeout=registry.total_timeout,
        concurrency=registry.concurrency,
        read_cache=registry.read_cache,
        revalidate_reads=not cache_first,
        include_issue_contents=include_issue_contents,
    )
    policies = [runtime.policy for runtime in reader.runtime.values()]
    # Filtering the readers must not demote the provider of an existing value.
    policies.extend(policy for policy in ranking if policy.source not in reader.runtime)
    priority = FieldPriority(policies)
    candidates: list[MetadataCandidate] = []
    unnumbered: dict[MetadataSource, ProviderIssueRead] = {}
    offers: dict[str, dict[str, int]] = {}

    def assemble(*, local: bool) -> MetadataSnapshot:
        return assemble_metadata(
            kind,
            identities,
            candidates,
            policies,
            now=now,
            current=current if local else None,
            previous=previous if local else None,
            overrides=overrides if local else frozenset(),
            replace_managed=replace_managed,
            parent_identities=parent_identities,
            fields=requested_fields,
            publisher_names=publisher_names,
            offers=offers if local else None,
        )

    snapshot = assemble(local=True)
    initial = {origin.field: origin for origin in snapshot.origins}
    needed = set()
    for field in requested_fields:
        # The separately verified LOCG profile is applied after ordinary providers.
        if kind is MetadataEntityKind.SERIES and field in SUPPLEMENTAL_SERIES_FIELDS:
            continue
        value = getattr(snapshot.values, field)
        missing = missing_metadata_value(value)
        origin = initial.get(field)
        if origin is not None and origin.user_override:
            continue
        if missing or (
            replace_managed
            and origin is not None
            and (
                origin.source is not None
                or origin.derivation is not None
                or origin.passive_release is not None
                or origin.provider_managed
            )
        ):
            needed.add(field)
    capability = {
        MetadataEntityKind.SERIES: SourceCapability.SERIES_DETAILS,
        MetadataEntityKind.ISSUE: SourceCapability.ISSUE_DETAILS,
        MetadataEntityKind.STORY_ARC: SourceCapability.STORY_ARC_DETAILS,
    }[kind]
    known = {identity.namespace: identity.external_id for identity in identities}
    outcomes = {}
    remaining = set()
    for source in reader.runtime:
        # Retain all ranking policies and identities, but only perform the failed reads.
        if only_sources is not None and source.value not in only_sources:
            continue
        if source.identity_namespace not in known:
            continue
        status = reader._unavailable(source, capability=capability)
        outcomes[source] = SourceOutcome(source=source, status=status or SourceStatus.NOT_QUERIED)
        if status is None:
            if kind is MetadataEntityKind.ISSUE and not any(
                parent.namespace is source.identity_namespace for parent in parent_identities
            ):
                raise MetadataAssemblyError("Issue refresh requires verified parent identities.")
            remaining.add(source)

    async def checked(candidate: MetadataCandidate) -> MetadataCandidate:
        if isinstance(candidate, ProviderIssueRead) and current is not None:
            return await reconcile_issue_references(
                reader,
                candidate,
                identities,
                parent_identities,
                current.issue_number_text,
                current.upc,
            )
        return candidate

    async def verify(candidate: ProviderIssueRead, *, cache_only: bool) -> bool:
        namespace = candidate.identity_namespace
        if candidate.external_id != known.get(namespace) or not any(
            parent.namespace == namespace and parent.external_id == candidate.series_external_id
            for parent in parent_identities
        ):
            raise MetadataAssemblyError("The GCD issue or its parent changed. Review the link.")
        try:
            await verify_standalone_issue(
                reader,
                candidate,
                current.issue_number_text if current else None,
                reviewed_issue_year,
                store_date=current.store_date if current else None,
                witnesses=edition_witnesses,
                approved=gcd_edition,
                cache_only=cache_only,
            )
        except MissingEditionEvidenceError as exc:
            outcomes[candidate.source] = SourceOutcome(
                source=candidate.source,
                status=exc.status,
                retry_after_seconds=exc.retry_after_seconds,
            )
            return False
        return True

    def project(candidate: ProviderIssueRead) -> ProviderIssueRead:
        nonlocal requested_fields
        # [nn] identifies the edition, not a number to transfer to the library.
        requested_fields = requested_fields - {"issue_number_text"}
        needed.discard("issue_number_text")
        unnumbered[candidate.source] = candidate
        return candidate.model_copy(update={"issue_number_text": "1"})

    # A freshly fetched catalog may already include this exact descriptive row.
    # Validate it through the same assembler, but still consult higher priorities.
    for initial_candidate in initial_candidates:
        if isinstance(initial_candidate, ProviderIssueRead) and is_gcd_unnumbered(
            initial_candidate
        ):
            if (
                not reviewed_issue_year
                or gcd_edition
                or not await verify(initial_candidate, cache_only=True)
            ):
                continue
            initial_candidate = project(initial_candidate)
        candidates.append(await checked(initial_candidate))
    snapshot = assemble(local=True)
    for candidate in candidates:
        remaining.discard(candidate.source)
        outcomes[candidate.source] = SourceOutcome(source=candidate.source, status=SourceStatus.OK)

    def rank(source: MetadataSource, field: str) -> FieldRank:
        return priority.rank(source, field_domain(kind, field))

    revisions = {source: runtime.policy.revision for source, runtime in reader.runtime.items()}
    deadline = asyncio.get_running_loop().time() + reader.total_timeout

    async def read(
        source: MetadataSource,
    ) -> (
        MetadataFetch[ProviderSeriesRead]
        | MetadataFetch[ProviderIssueRead]
        | MetadataFetch[ProviderStoryArcRead]
    ):
        identifier = known[source.identity_namespace]
        try:
            async with asyncio.timeout_at(deadline):
                if kind is MetadataEntityKind.SERIES:
                    return await reader.series(source, identifier)
                if kind is MetadataEntityKind.ISSUE:
                    return await reader.issue(source, identifier)
                return await reader.story_arc(source, identifier)
        except TimeoutError:
            return MetadataFetch(status=SourceStatus.TIMEOUT)

    while (
        remaining and (needed or edition_evidence) and asyncio.get_running_loop().time() < deadline
    ):
        offered = assemble(local=False)
        winners = {origin.field: origin.managed_source for origin in offered.origins}
        choices = []
        for field in needed:
            winner = winners.get(field)
            eligible = [
                source
                for source in remaining
                if (
                    field != "image_url"
                    or source not in {MetadataSource.GCD_LOCAL, MetadataSource.GCD_API_V2}
                )
                and (kind != MetadataEntityKind.ISSUE or can_supply_issue_field(source, field))
                and (
                    kind is not MetadataEntityKind.SERIES
                    or field != "genres"
                    or source is MetadataSource.METRON_API
                )
                and offers_publication_field(kind, source, field)
                and (winner is None or rank(source, field) < rank(winner, field))
            ]
            if eligible:
                source = min(eligible, key=lambda source: rank(source, field))
                choices.append((rank(source, field), source))
        if edition_evidence and MetadataSource.GCD_LOCAL in remaining:
            choices.append((rank(MetadataSource.GCD_LOCAL, "title"), MetadataSource.GCD_LOCAL))
        if not choices:
            break
        # Only leaders for still-needed fields can overlap. Fallbacks must wait
        # until we know what is missing; validation and assembly stay ordered.
        leaders = list(dict.fromkeys(source for _, source in sorted(choices)))[: reader.concurrency]
        results = await ordered_reads(leaders, read)
        for source, result in zip(leaders, results, strict=True):
            remaining.remove(source)
            outcomes[source] = SourceOutcome(
                source=source, status=result.status, retry_after_seconds=result.retry_after_seconds
            )
            if result.status is SourceStatus.INCOMPATIBLE_RESPONSE:
                # The read guard also uses this status for wrong native IDs/parents.
                # Falling back would let provider priority conceal exact disagreement.
                raise MetadataAssemblyError("Source metadata requires review before refresh.")
            if result.status is SourceStatus.OK and result.data is not None:
                candidate = result.data
                if excluded_crosslinks and isinstance(
                    candidate, (ProviderIssueRead, ProviderSeriesRead)
                ):
                    candidate = candidate.model_copy(
                        update={
                            "cross_identities": [
                                r
                                for r in candidate.cross_identities
                                if r not in excluded_crosslinks
                            ]
                        }
                    )
                if (
                    reviewed_issue_year is not None
                    and isinstance(candidate, ProviderIssueRead)
                    and needs_edition_check(candidate, gcd_edition)
                ):
                    if not await verify(candidate, cache_only=False):
                        continue
                    if gcd_edition:
                        # A reviewed link can intentionally point at a different printing.
                        # Keep this record for identity and catalog purposes, but don't
                        # transfer the other printing's publication facts to the library.
                        dates = {"store_date", "cover_date", "publication_date"}
                        requested_fields = requested_fields - dates
                        needed.difference_update(dates)
                        candidate = candidate.model_copy(
                            update={
                                "indicia_publisher": None,
                                "cover_brands": None,
                                "publication_frequency": None,
                                "page_count_choice": None,
                            }
                        )
                    if is_gcd_unnumbered(candidate):
                        candidate = project(candidate)
                candidates.append(await checked(candidate))
                snapshot = assemble(local=True)
    return MetadataRefreshSnapshot(
        snapshot=snapshot,
        offers=offers,
        outcomes=tuple(outcomes.values()),
        revisions=revisions,
        candidates=tuple(unnumbered.get(item.source, item) for item in candidates),
    )
