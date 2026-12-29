"""Shared issue-only writes for complete catalogs and bounded source windows."""

from dataclasses import replace
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus
from pullbox.schemas.series_metadata_links import ProviderMatch
from pullbox.services.metadata_assembly import assemble_metadata
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_credits import write_issue_credits
from pullbox.services.metadata_entity_values import apply_issue_metadata_values
from pullbox.services.metadata_identity_attachment import attach_verified_identities
from pullbox.services.metadata_identity_review import (
    record_identity_observation,
    unlinked_issue_ids,
)
from pullbox.services.metadata_locg_enrichment import IssueReleaseFacts, enrich_issue_snapshot
from pullbox.services.metadata_series_adoption import (
    SourceIssueBatch as SourceIssueBatch,
)
from pullbox.services.metadata_series_adoption import (
    _identities,
    _metadata_label,
    _request,
    _require_unowned_issues,
    _validate_issue_batch,
)
from pullbox.services.metadata_series_refresh_state import ISSUE_FIELDS, SeriesRefreshState
from pullbox.services.metadata_service import classify_issue_metadata
from pullbox.services.metron_crosslinks import new_links_from_claims
from pullbox.services.series_metadata_links import SOURCE_LABELS


class IssueCatalogConflictError(ValueError):
    """A source issue cannot safely update its canonical library target."""


async def apply_issue_batch(
    session: AsyncSession,
    state: SeriesRefreshState,
    batch: SourceIssueBatch,
    now: datetime,
    *,
    complete: bool = False,
    reconcile_crosswalks: bool = False,
    preserve_issue_number: bool = False,
    replace_managed: bool = False,
    release_facts: tuple[IssueReleaseFacts, ...] = (),
    deferred_matches: list[ProviderMatch] | None = None,
    linked_siblings: bool = False,
    complete_missing_only: bool = False,
) -> tuple[int, ...]:
    """Apply to a locked, revalidated read set; return exactly the created IDs.

    The caller owns transaction rollback, series metadata, completeness and
    checkpoint updates. This writer never starts provider or filesystem work.
    """
    source = batch.source
    if complete_missing_only and not complete:
        raise IssueCatalogConflictError("Completion needs a full, verified catalog.")
    if reconcile_crosswalks and not complete:
        raise IssueCatalogConflictError("Linked issue reconciliation requires a complete catalog.")
    parent = ExternalIdentityRef(
        source.identity_namespace, MetadataEntityKind.SERIES, batch.series_external_id
    )
    policy = next((item for item in state.policies if item.source is source), None)
    if (
        parent.external_id != batch.series_external_id
        or parent not in state.series.identities
        or policy is None
        or not policy.enabled
        or policy.revision != batch.source_revision
    ):
        raise IssueCatalogConflictError("Catalog source or verified series identity changed.")
    try:
        numbers = _validate_issue_batch(batch)
    except ValueError as exc:
        raise IssueCatalogConflictError(str(exc)) from exc
    by_identity = {identity: item for item in state.issues for identity in item.identities}
    parent_namespaces = {identity.namespace for identity in state.series.identities}
    paired = {
        ref.namespace
        for ref in batch.metron_parents
        if source is MetadataSource.METRON_API
        and complete
        and ref in state.series.identities
        and ref.namespace in {IdentityNamespace.COMICVINE, IdentityNamespace.GCD}
    }
    offered = {
        ExternalIdentityRef(source.identity_namespace, MetadataEntityKind.ISSUE, item.external_id)
        for item in batch.issues
    }
    missing = {
        identity for identity in by_identity if identity.namespace is source.identity_namespace
    } - offered
    if complete and missing:
        raise IssueCatalogConflictError(
            "The provider removed existing issue identities. "
            "Review the catalog; existing issues and files were kept."
        )
    by_number = {item.values.issue_number_text: item for item in state.issues}
    unlinked = await unlinked_issue_ids(session, state.series.local_id)
    prepared = []
    unproven = []
    release_by_issue = {item.local_id: item for item in release_facts}
    for metadata, (number, text) in zip(batch.issues, numbers, strict=True):
        identity = ExternalIdentityRef(
            source.identity_namespace, MetadataEntityKind.ISSUE, metadata.external_id
        )
        existing = by_identity.get(identity)
        local_match = existing or by_number.get(text)
        if local_match and (excluded := unlinked.get(local_match.local_id)):
            if identity in excluded:
                continue
            metadata = metadata.model_copy(
                update={
                    "cross_identities": [r for r in metadata.cross_identities if r not in excluded]
                }
            )
        if reconcile_crosswalks:
            # Native membership plus a verified local crosswalk proves overlap;
            # equal issue numbers alone never authorize attachment.
            matches = {
                by_identity[claim].local_id: by_identity[claim]
                for claim in _identities(metadata, MetadataEntityKind.ISSUE)
                if claim in by_identity and claim.namespace in parent_namespaces
            }
            if len(matches) > 1:
                raise IssueCatalogConflictError(
                    "Provider crosswalks identify different library issues. Review their matches."
                )
            if matches:
                existing = next(iter(matches.values()))
                if any(
                    claim.namespace is identity.namespace and claim != identity
                    for claim, _, _ in existing.claims
                ):
                    raise IssueCatalogConflictError(
                        "This issue already has a different provider identity. Review its match."
                    )
        if existing is not None and existing.values.issue_number_text != text:
            raise IssueCatalogConflictError(
                "A provider issue was renumbered. Review the issue match; existing files were kept."
            )
        if complete_missing_only and existing is not None:
            continue
        if existing is None and text in by_number:
            local = by_number[text]
            has_provider_id = any(ref.namespace is identity.namespace for ref, _, _ in local.claims)
            if identity.namespace is IdentityNamespace.COMICVINE and local.comicvine_id is not None:
                has_provider_id = True
            if not metadata.cross_identities and not has_provider_id:
                if (
                    reconcile_crosswalks
                    and deferred_matches is not None
                    and (
                        linked_siblings
                        or any(ref.namespace in parent_namespaces for ref in local.identities)
                    )
                ):
                    # A number collision cannot undo independently verified siblings.
                    # Never assemble values, create a duplicate or record an ID from this row.
                    unproven.append(metadata)
                    deferred_matches.append(
                        ProviderMatch(
                            issue_id=local.local_id,
                            number=text,
                            source=source,
                            external_id=metadata.external_id,
                        )
                    )
                    continue
                raise IssueCatalogConflictError(
                    f"A matching number alone cannot confirm issue #{text}. Open it and choose "
                    "Link provider under Metadata sources. Compare it with "
                    f"{SOURCE_LABELS[source]} issue ID {identity.external_id}. "
                    "Confirm only if they match, then refresh "
                    "the series again. Your file was not changed."
                )
            raise IssueCatalogConflictError(
                f"The provider identity for issue #{text} could not be verified. "
                "Review its provider matches; no issues were reassigned."
            )
        matched = tuple(ref for ref in metadata.cross_identities if ref.namespace in paired)
        if matched and existing:
            try:
                matched = new_links_from_claims(matched, MetadataEntityKind.ISSUE, existing.claims)
            except ValueError as exc:
                raise IssueCatalogConflictError(f"Issue #{text}: {exc}") from exc
        fields = ISSUE_FIELDS
        if preserve_issue_number:
            fields = fields - {"issue_number_text"}
        if existing and existing.gcd_edition and source.identity_namespace is IdentityNamespace.GCD:
            fields = fields - {"cover_date", "store_date"}
        snapshot = assemble_metadata(
            MetadataEntityKind.ISSUE,
            tuple(dict.fromkeys((*(existing.identities if existing else ()), identity, *matched))),
            [metadata.model_copy(update={"issue_number_text": text})],
            state.policies,
            now=now,
            current=existing.values if existing else None,
            previous=existing.baseline if existing else None,
            parent_identities=state.series.identities,
            replace_managed=replace_managed,
            fields=fields,
        )
        if existing is not None:
            snapshot = enrich_issue_snapshot(
                snapshot,
                release_by_issue.get(existing.local_id),
                now=now,
                policies=state.policies if replace_managed and not existing.gcd_edition else (),
            )
        prepared.append((existing, metadata, number, text, snapshot))
    new_metadata = tuple(metadata for old, metadata, *_rest in prepared if old is None)
    if len(state.issues) + len(new_metadata) > 10000:
        raise IssueCatalogConflictError("The combined catalog exceeds the 10,000 issue limit.")
    if new_metadata or unproven:
        await _require_unowned_issues(session, replace(batch, issues=(*new_metadata, *unproven)))
    series = await session.get(Series, state.series.local_id)
    if series is None:
        raise IssueCatalogConflictError("The series no longer exists.")
    existing_issues = {
        item.id: item
        for item in await session.scalars(select(Issue).where(Issue.series_id == series.id))
    }
    created = []
    for offset in range(0, len(prepared), 200):
        pending = []
        for existing, metadata, number, text, snapshot in prepared[offset : offset + 200]:
            issue = existing_issues.get(existing.local_id) if existing else None
            if issue is None:
                issue = Issue(
                    series_id=series.id,
                    issue_number=number,
                    issue_number_text=text,
                    status=IssueStatus.WANTED
                    if series.monitored and not complete_missing_only
                    else IssueStatus.SKIPPED,
                    issue_type=classify_issue_metadata(series.series_type, metadata.title)[1],
                    metadata_source=_metadata_label(source),
                )
                session.add(issue)
            apply_issue_metadata_values(issue, snapshot.values)
            pending.append((issue, existing, metadata, snapshot))
        await session.flush()
        await attach_verified_identities(
            session,
            [
                _request(batch, metadata, ref, issue.id)
                for issue, old, metadata, snapshot in pending
                for ref in snapshot.identities
                if old is None or ref not in old.identities
            ],
            require_current_ownership=True,
        )
        from pullbox.services.character_registry import index_issue_cast
        from pullbox.services.issue_reference_pages import remember_metron_pages
        from pullbox.services.publication_classification import record_issue

        await remember_metron_pages(session, ((issue.id, row) for issue, _, row, _ in pending))
        for issue, old, metadata, snapshot in pending:
            await index_issue_cast(session, issue.id, metadata)
            if old is None:
                created.append(issue.id)
                if complete_missing_only:
                    await record_issue(session, issue.id, metadata)
                for crosswalk in snapshot.observed_identities:
                    await record_identity_observation(
                        session, _request(batch, metadata, crosswalk, issue.id, observation=True)
                    )
        await write_issue_credits(
            session, {issue.id: item.values.credits for issue, _, _, item in pending}
        )
        await save_metadata_baselines(
            session,
            [
                MetadataBaselineWrite(issue.id, item, old.baseline_revision if old else 0)
                for issue, old, _, item in pending
            ],
            workflow="catalog",
        )
    return tuple(created)
