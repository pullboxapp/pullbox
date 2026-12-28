"""Reviewed issue links require a verified series parent and never touch files."""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError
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
from pullbox.core.metadata_identity_state import IdentityVerificationAction as Action
from pullbox.core.metadata_identity_state import IdentityVerificationState as State
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, IssueIdentityEvent
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.series import IssueCatalogState
from pullbox.schemas.issue_metadata_links import (
    IssueCandidatesQuery,
    IssueLinkCandidates,
    IssueLinkCurrent,
    IssueLinkPreview,
    IssueLinkQuery,
    IssueLinkSource,
    IssueLinksRead,
)
from pullbox.schemas.metadata_identity_review import IdentityReviewRead
from pullbox.schemas.metadata_sources import (
    ProviderIssueRead,
    SourceCapability,
    SourceStatus,
)
from pullbox.schemas.series_metadata_links import (
    MetadataLinkReceipt,
    SeriesLinkConfirm,
    SeriesLinkIdentity,
)
from pullbox.services.gcd_unnumbered import (
    EditionWitness,
    ReviewedEdition,
    compare_edition,
    edition_catalog_pages,
    is_gcd_unnumbered,
    numbered_edition_conflict,
    proof_token,
    provider_edition,
    recheck_standalone_issue,
    verify_standalone_issue,
)
from pullbox.services.issue_number_consolidation import pending
from pullbox.services.metadata_assembly import assemble_metadata
from pullbox.services.metadata_discovery import MetadataSourceRegistry, describe_source_policies
from pullbox.services.metadata_enrichment import fill_linked_metadata
from pullbox.services.metadata_identity_review import (
    apply_identity_review,
    preview_identity_review,
    record_identity_observation,
    unlinked_issue_ids,
    unlinked_series_ids,
)
from pullbox.services.metadata_read_cache import source_read_cache
from pullbox.services.metadata_series_refresh_state import (
    ISSUE_FIELDS,
    SeriesRefreshState,
    read_series_refresh_state,
)
from pullbox.services.metadata_sources import load_source_runtime
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.metron_crosslinks import attach_links, issue_links, saved_links
from pullbox.services.series_metadata_links import SOURCE_LABELS, link_review_failure


@dataclass(frozen=True)
class IssueLinkContext:
    current: IssueLinkCurrent
    series_year: int | None
    store_date: date | None
    parents: tuple[tuple[ExternalIdentityRef, State | None, int], ...]
    other_claims: tuple[tuple[str, str, str, int], ...]
    edition_inputs: tuple[object, ...]
    witnesses: tuple[EditionWitness, ...] = ()

    @property
    def verified_parents(self) -> tuple[ExternalIdentityRef, ...]:
        return tuple(ref for ref, status, _ in self.parents if status is State.VERIFIED)


async def _state(session: AsyncSession, issue_id: int) -> SeriesRefreshState:
    series_id = await session.scalar(select(Issue.series_id).where(Issue.id == issue_id))
    if series_id is None:
        raise NotFoundError("Issue", issue_id)
    return await read_series_refresh_state(
        session, series_id, issue_ids=(issue_id,), allow_partial_catalog=True
    )


async def _context(
    session: AsyncSession, issue_id: int, source: MetadataSource
) -> IssueLinkContext:
    state = await _state(session, issue_id)
    return _context_from_state(state, source)


def _context_from_state(state: SeriesRefreshState, source: MetadataSource) -> IssueLinkContext:
    issue = state.issues[0]
    claims = tuple(
        (ref.namespace.value, ref.external_id, status.value if status else "unknown", revision)
        for ref, status, revision in issue.claims
        if ref.namespace is not source.identity_namespace
    )
    if issue.comicvine_id and source.identity_namespace is not IdentityNamespace.COMICVINE:
        claims += (("comicvine", str(issue.comicvine_id), "legacy", 0),)
    return IssueLinkContext(
        IssueLinkCurrent(
            series_id=state.series.local_id,
            series_title=state.series.values.title or "Untitled series",
            issue_number_text=issue.values.issue_number_text or "",
            alternative_number=issue.values.alternative_number,
            title=issue.values.title,
            cover_date=issue.values.cover_date,
            page_count=edition_catalog_pages(issue.values.page_count, issue.baseline),
        ),
        state.series.values.year_start,
        issue.values.store_date,
        state.series.claims,
        claims,
        (
            state.series.values.publisher,
            state.series.values.series_type,
            state.series.values.binding,
            state.series.values.issue_count,
            state.series.values.year_start_uncertain,
            issue.issue_type,
            issue.values.edition_format,
            issue.values.isbn,
            issue.values.upc,
            issue.values.gtin,
            issue.linked_codes,
        ),
        issue.witnesses,
    )


def _parent(context: IssueLinkContext, source: MetadataSource) -> ExternalIdentityRef:
    for ref, state, _ in context.parents:
        if ref.namespace is source.identity_namespace and state is State.VERIFIED:
            return ref
    raise ValueError("Link this provider to the series first, then review this issue match.")


def _revision(
    context: IssueLinkContext,
    source: MetadataSource,
    revision: int,
    *,
    proof: str | None = None,
    confirm_edition: bool = False,
    reviewed: ReviewedEdition | None = None,
) -> str:
    # Only a review freshness digest, never authentication or password storage.
    payload = {
        "purpose": "issue-link-v1",
        "current": context.current.model_dump(mode="json"),
        "parents": [
            (ref.namespace.value, ref.external_id, state, rev)
            for ref, state, rev in context.parents
        ],
        "other_claims": context.other_claims,
        "source": source.value,
        "revision": revision,
    }
    if proof is not None:
        payload["unnumbered_one_shot"] = (
            context.series_year,
            context.store_date.isoformat() if context.store_date else None,
            proof,
        )
    if confirm_edition:
        payload["edition_inputs"] = context.edition_inputs
        if reviewed:
            payload["reviewed_edition"] = reviewed.model_dump()
        payload["edition_witnesses"] = [
            (w.label, w.revision, w.sale.isoformat(), w.gcd_id, w.title, w.binding)
            for w in context.witnesses
        ]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


async def _lock(session: AsyncSession, context: IssueLinkContext, issue_id: int) -> None:
    await session.execute(
        select(MetadataSourceConfig)
        .order_by(MetadataSourceConfig.source)
        .with_for_update(read=True)
    )
    await session.execute(
        select(Series.id).where(Series.id == context.current.series_id).with_for_update()
    )
    await session.execute(select(Issue.id).where(Issue.id == issue_id).with_for_update())


async def _registry(session: AsyncSession, *, gcd_api_enabled: bool) -> MetadataSourceRegistry:
    return MetadataSourceRegistry(
        await load_source_runtime(session, gcd_api_enabled=gcd_api_enabled),
        gcd_api_enabled=gcd_api_enabled,
        read_cache=source_read_cache(session),
    )


async def read_issue_links(
    session: AsyncSession,
    issue_id: int,
    *,
    gcd_api_enabled: bool,
    locg_enabled: bool = False,
    include_page_urls: bool = False,
) -> IssueLinksRead:
    state = await _state(session, issue_id)
    issue = state.issues[0]
    owned = {ref.namespace for ref, _, _ in issue.claims}
    parents = {ref.namespace: ref for ref in state.series.identities}
    providers = describe_source_policies(list(state.policies), gcd_api_enabled=gcd_api_enabled)
    available = [
        item
        for item in providers
        if item.enabled
        and item.availability is None
        and SourceCapability.ISSUE_DETAILS in item.capabilities
    ]
    syncing = (
        await session.scalar(
            select(Series.issue_catalog_state).where(Series.id == state.series.local_id)
        )
        is IssueCatalogState.HYDRATING
    )
    snapshot = assemble_metadata(
        MetadataEntityKind.ISSUE,
        issue.identities,
        [],
        list(state.policies),
        now=datetime.now(UTC),
        current=issue.values,
        previous=issue.baseline,
        fields=ISSUE_FIELDS,
        parent_identities=state.series.identities,
    )
    verified = {ref.namespace for ref in issue.identities} & parents.keys()
    if state.series.edition and state.series.edition.issue_id == issue_id:
        verified.add(IdentityNamespace.LOCG)
    # Cached page addresses are for display, not part of link approval fingerprints.
    pages = (
        {(p.namespace, p.external_id): p.url for p in issue.provider_links}
        if include_page_urls
        else {}
    )
    return IssueLinksRead(
        number_conflict=pending(issue.values, issue.baseline),
        can_link_locg_edition=locg_enabled
        and not syncing
        and state.series.edition_target == issue_id,
        current=_context_from_state(state, MetadataSource.METRON_API).current,
        identities=[
            SeriesLinkIdentity(
                namespace=ref.namespace,
                external_id=ref.external_id,
                state=status,
                page_url=pages.get((ref.namespace, ref.external_id)),
            )
            for ref, status, _ in issue.claims
            if status is not None
        ],
        sources=[
            IssueLinkSource(
                source=item.source,
                label=SOURCE_LABELS[item.source],
                series_external_id=parents[item.source.identity_namespace].external_id,
            )
            for item in available
            if item.source.identity_namespace in parents
            and item.source.identity_namespace not in owned
            and SourceCapability.ISSUE_LIST in item.capabilities
        ]
        + (
            [
                IssueLinkSource(
                    source="locg",
                    label="LOCG (experimental)",
                    series_external_id=parents[IdentityNamespace.LOCG].external_id,
                )
            ]
            if locg_enabled
            and not syncing
            and IdentityNamespace.LOCG in parents
            and IdentityNamespace.LOCG not in owned
            else []
        ),
        origins=list(snapshot.origins),
        syncing=syncing,
        can_refresh=not syncing
        and (
            (locg_enabled and IdentityNamespace.LOCG in verified)
            or any(item.source.identity_namespace in verified for item in available)
        ),
    )


async def issue_link_candidates(
    session: AsyncSession, issue_id: int, query: IssueCandidatesQuery, *, gcd_api_enabled: bool
) -> IssueLinkCandidates:
    context = await _context(session, issue_id, query.source)
    parent = _parent(context, query.source)
    registry = await _registry(session, gcd_api_enabled=gcd_api_enabled)
    revision = registry.runtime[query.source].policy.revision
    await session.rollback()
    result = await registry.issues(query.source, parent.external_id, page=query.page)
    edition = None
    if result.data and result.data.total == 1 and len(result.data.results) == 1:
        row = result.data.results[0]
        if row.series_external_id == parent.external_id and (
            is_gcd_unnumbered(row) or row.issue_number_text == "1"
        ):
            edition = await provider_edition(registry, row)
    current = await _context(session, issue_id, query.source)
    updated = await _registry(session, gcd_api_enabled=gcd_api_enabled)
    if current != context or updated.runtime[query.source].policy.revision != revision:
        raise ValueError("The issue or source settings changed. Load the provider issues again.")
    response = IssueLinkCandidates.model_validate(result, from_attributes=True)
    response.edition_comparison = await compare_edition(session, context.current.series_id, edition)
    return response


async def preview_issue_link(
    session: AsyncSession, issue_id: int, query: IssueLinkQuery, *, gcd_api_enabled: bool
) -> IssueLinkPreview:
    state = await _state(session, issue_id)
    context = _context_from_state(state, query.source)
    parent = _parent(context, query.source)
    registry = await _registry(session, gcd_api_enabled=gcd_api_enabled)
    revision = registry.runtime[query.source].policy.revision
    await session.rollback()
    result = await registry.issue(query.source, query.external_id)
    if result.status is not SourceStatus.OK or result.data is None:
        raise ValueError(link_review_failure(query, result))
    candidate = result.data
    unnumbered = is_gcd_unnumbered(candidate)
    try:
        number = None if unnumbered else normalize_issue_number_text(candidate.issue_number_text)
    except ValueError:
        raise ValueError(
            "This provider designation cannot be verified as an exact issue number. "
            "Check the printing and choose the base issue. No links were changed."
        ) from None
    if (
        candidate.source is not query.source
        or candidate.identity_namespace is not query.source.identity_namespace
        or candidate.external_id != query.external_id
        or candidate.series_external_id != parent.external_id
        or (not unnumbered and number != context.current.issue_number_text)
    ):
        raise ValueError(
            "This provider issue disagrees with the series or exact issue number. "
            "Choose another match; no links were changed."
        )
    proof = None
    support = None
    if unnumbered or numbered_edition_conflict(state, candidate):
        support = await verify_standalone_issue(
            registry,
            candidate,
            context.current.issue_number_text,
            context.series_year,
            store_date=context.store_date,
            witnesses=context.witnesses,
            review=state,
        )
        proof = proof_token(registry, candidate)
    if any(
        cross.entity_kind is not MetadataEntityKind.ISSUE
        or any(
            namespace == cross.namespace.value and external_id != cross.external_id
            for namespace, external_id, *_ in context.other_claims
        )
        for cross in candidate.cross_identities
    ):
        raise ValueError(
            "This provider identifies a different issue than your existing match. "
            "No links were changed."
        )
    excluded_parents: frozenset[ExternalIdentityRef] = frozenset()
    if candidate.cross_identities:
        unlinked = await unlinked_issue_ids(session, context.current.series_id, issue_id)
        excluded_parents = frozenset(await unlinked_series_ids(session, context.current.series_id))
        await session.rollback()
        candidate = candidate.model_copy(
            update={
                "cross_identities": [
                    r for r in candidate.cross_identities if r not in unlinked.get(issue_id, ())
                ]
            }
        )
    additions = await issue_links(
        registry,
        candidate,
        context.parents,
        context.other_claims,
        excluded_parents=excluded_parents,
    )
    edition = await provider_edition(registry, candidate)
    async with metadata_write_scope(session):
        await _lock(session, context, issue_id)
        updated = await _registry(session, gcd_api_enabled=gcd_api_enabled)
        if (
            updated.runtime[query.source].policy.revision != revision
            or updated._unavailable(query.source, capability=SourceCapability.ISSUE_DETAILS)
            or context != await _context(session, issue_id, query.source)
            or (proof is not None and proof != proof_token(updated, candidate))
        ):
            raise ValueError("The issue or source settings changed. Preview the match again.")
        if proof is not None:
            await recheck_standalone_issue(
                session, updated, context.current.series_id, issue_id, candidate
            )
        identity = ExternalIdentityRef(
            query.source.identity_namespace, MetadataEntityKind.ISSUE, query.external_id
        )
        saved = await record_identity_observation(
            session,
            IdentityEventRequest(
                uuid4(),
                issue_id,
                Action.OBSERVE,
                IdentityEventEvidence(
                    ExactIdentityEvidence(
                        identity, IdentityEvidenceKind.PROVIDER_RESULT, query.source
                    ),
                    _revision(
                        context,
                        query.source,
                        revision,
                        proof=proof,
                        confirm_edition=support is not None,
                        reviewed=support if isinstance(support, ReviewedEdition) else None,
                    ),
                    source_identity=identity,
                    parent_identity=parent,
                    additional_links=additions,
                ),
            ),
        )
        review = IdentityReviewRead.model_validate(
            await preview_identity_review(
                session, MetadataEntityKind.ISSUE, issue_id, saved.event_id
            )
        )
    return IssueLinkPreview(
        edition_support=support.label if isinstance(support, EditionWitness) else None,
        edition_conflict=isinstance(support, ReviewedEdition),
        edition_comparison=await compare_edition(session, context.current.series_id, edition),
        current=context.current,
        candidate=candidate,
        source_revision=revision,
        review=review,
        additional_links=additions,
    )


async def _retained_detail(
    session: AsyncSession,
    issue_id: int,
    body: SeriesLinkConfirm,
    context: IssueLinkContext,
    state: SeriesRefreshState,
    *,
    gcd_api_enabled: bool,
) -> tuple[ProviderIssueRead | None, EditionWitness | ReviewedEdition | None]:
    """Read an exact local row or the preview's API cache, never call a remote provider."""
    event = await session.get(IssueIdentityEvent, body.event_id)
    if event is None or event.issue_id != issue_id:
        raise ValueError("This saved match no longer exists. Preview it again.")
    review = IdentityReviewRead.model_validate(
        await preview_identity_review(session, MetadataEntityKind.ISSUE, issue_id, body.event_id)
    )
    if (
        review.fingerprint != body.fingerprint
        or review.review_revision != body.review_revision
        or review.owner_local_id not in (None, issue_id)
        or review.current_external_id is not None
    ):
        return None, None
    try:
        source = MetadataSource(json.loads(event.request_json)["origin"]["source_instance"])
    except (KeyError, TypeError, ValueError):
        return None, None
    reader = await _registry(session, gcd_api_enabled=gcd_api_enabled)
    if reader.runtime[source].policy.revision != body.source_revision or reader._unavailable(
        source, capability=SourceCapability.ISSUE_DETAILS
    ):
        return None, None
    await session.rollback()
    try:
        if source in {MetadataSource.COMICVINE_LOCAL, MetadataSource.GCD_LOCAL}:
            result = await reader.issue(source, review.external_id)
            detail = result.data if result.status is SourceStatus.OK else None
        elif reader.read_cache:
            cached = await reader.read_cache.peek_issue(
                source, reader.runtime[source].policy.cache_revision, review.external_id
            )
            detail = cached[1] if cached else None
        else:
            return None, None
        if detail is not None and (
            is_gcd_unnumbered(detail) or numbered_edition_conflict(state, detail)
        ):
            support = await verify_standalone_issue(
                reader,
                detail,
                context.current.issue_number_text,
                context.series_year,
                store_date=context.store_date,
                witnesses=context.witnesses,
                review=state,
                cache_only=True,
            )
            return detail, support
        return detail, None
    except ValueError:
        return None, None


async def confirm_issue_link(
    session: AsyncSession,
    issue_id: int,
    body: SeriesLinkConfirm,
    *,
    user_id: int,
    gcd_api_enabled: bool,
    confirm_edition: bool = False,
) -> MetadataLinkReceipt:
    state = await _state(session, issue_id)
    context = _context_from_state(state, MetadataSource.METRON_API)
    detail, support = await _retained_detail(
        session, issue_id, body, context, state, gcd_api_enabled=gcd_api_enabled
    )
    reviewed = support if isinstance(support, ReviewedEdition) else None
    filled = 0
    skipped = False
    async with metadata_write_scope(session):
        await _lock(session, context, issue_id)
        event = await session.get(IssueIdentityEvent, body.event_id)
        if event is None or event.issue_id != issue_id:
            raise ValueError("This saved match no longer exists. Preview it again.")
        try:
            evidence = json.loads(event.request_json)
            source = MetadataSource(evidence["origin"]["source_instance"])
            digest = evidence["evidence_revision"]
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError("Preview this provider match before linking it.") from exc
        current = await _context(session, issue_id, source)
        registry = await _registry(session, gcd_api_enabled=gcd_api_enabled)
        parent = _parent(current, source)
        additions = saved_links(source, evidence)
        digest_matches = not confirm_edition and digest == _revision(
            current, source, body.source_revision
        )
        unnumbered = False
        if not digest_matches and source.identity_namespace is IdentityNamespace.GCD:
            proof = proof_token(registry, detail)
            digest_matches = proof is not None and digest == _revision(
                current,
                source,
                body.source_revision,
                proof=proof,
                confirm_edition=confirm_edition,
                reviewed=reviewed,
            )
            # Older tabs can display a new preview but only send ordinary link approval.
            if (
                not confirm_edition
                and not digest_matches
                and proof is not None
                and detail is not None
                and support is not None
                and digest
                == _revision(
                    current,
                    source,
                    body.source_revision,
                    proof=proof,
                    confirm_edition=True,
                    reviewed=reviewed,
                )
            ):
                raise ValueError(
                    "The Store dates differ. Reload the issue page, review the GCD match again, "
                    "and choose Confirm GCD edition only if the binding and printing match. "
                    "No link was changed."
                )
            if confirm_edition:
                digest_matches = (
                    digest_matches
                    and support is not None
                    and context.edition_inputs == current.edition_inputs
                    and context.witnesses == current.witnesses
                    and detail is not None
                    and (is_gcd_unnumbered(detail) or numbered_edition_conflict(state, detail))
                    and detail.source is source
                    and detail.external_id == event.external_id
                    and detail.series_external_id == parent.external_id
                )
            if digest_matches:
                await recheck_standalone_issue(
                    session, registry, current.current.series_id, issue_id, detail
                )
                unnumbered = True
        if (
            state.series.local_id != current.current.series_id
            or registry.runtime[source].policy.revision != body.source_revision
            or registry._unavailable(source, capability=SourceCapability.ISSUE_DETAILS)
        ):
            raise ValueError("The issue or source settings changed. Preview the match again.")
        receipt = await apply_identity_review(
            session,
            MetadataEntityKind.ISSUE,
            issue_id,
            body.event_id,
            action=Action.CONFIRM,
            fingerprint=body.fingerprint,
            review_revision=body.review_revision,
            actor_user_id=user_id,
            replay_only=not digest_matches,
        )
        if reviewed and confirm_edition and not receipt.replayed:
            # Keep the accepted exception on this active link only. Unlinking
            # removes it; the original identity event stays immutable.
            link = (
                await session.scalars(
                    select(IssueExternalIdentity)
                    .where(
                        IssueExternalIdentity.issue_id == issue_id,
                        IssueExternalIdentity.identity_namespace == IdentityNamespace.GCD,
                        IssueExternalIdentity.external_id == reviewed.issue,
                    )
                    .execution_options(populate_existing=True)
                )
            ).one()
            locator = json.loads(link.evidence_locator or "{}")
            locator["gcd_edition"] = reviewed.model_dump()
            link.evidence_locator = json.dumps(locator, sort_keys=True)
        if additions and not receipt.replayed:
            await attach_links(
                session,
                additions,
                digest,
                current.current.series_id,
                parent.external_id,
                parents=current.verified_parents,
                issue_id=issue_id,
                metron_issue_id=event.external_id,
            )
        # A date discrepancy authorizes the identity only, not a metadata change.
        if not receipt.replayed and not confirm_edition:
            try:
                if (
                    detail is None
                    or detail.source is not source
                    or detail.identity_namespace is not source.identity_namespace
                    or detail.external_id != event.external_id
                    or detail.series_external_id != parent.external_id
                    or is_gcd_unnumbered(detail) != unnumbered
                ):
                    raise ValueError("No matching issue detail.")
                if unnumbered:
                    # Only the exact standalone proof above permits [nn] under library #1.
                    detail = detail.model_copy(update={"issue_number_text": "1"})
                if (
                    normalize_issue_number_text(detail.issue_number_text)
                    != current.current.issue_number_text
                ):
                    raise ValueError("The provider designation changed.")
                async with metadata_write_scope(session):
                    filled = await fill_linked_metadata(
                        session, current.current.series_id, None, {issue_id: detail}
                    )
            except ValueError:
                # Keep the reviewed identity, not a partial or unverified metadata update.
                skipped = True
    return MetadataLinkReceipt(
        event_id=receipt.event_id,
        replayed=receipt.replayed,
        filled_fields=filled,
        fill_skipped=skipped,
    )
