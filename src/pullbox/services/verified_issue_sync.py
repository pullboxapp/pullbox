"""Bound, offline evidence for two legacy issue XML repairs."""

import re
from collections.abc import Container
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.issue_notes import UneditableNotesError, document_notes
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.schemas.issue_metadata_editor import EditorXmlField
from pullbox.schemas.metadata_snapshot import (
    AgeClassification,
    ContentRating,
    FieldOrigin,
    MetadataSnapshot,
    SharedAgeRating,
    field_domain,
)
from pullbox.schemas.metadata_sources import ProviderIssueRead, SourceStatus
from pullbox.services import editor_observations
from pullbox.services.archive_metadata_preservation import preserved_roots
from pullbox.services.archive_metadata_reconciliation import ArchiveMetadataReconciliation
from pullbox.services.archive_series_metadata import verified_metron_pair
from pullbox.services.gcd_local_activation import active_snapshot
from pullbox.services.metadata_discovery import MetadataSourceError
from pullbox.services.metadata_read_cache import source_read_cache
from pullbox.services.metadata_series_refresh_state import SeriesRefreshState

_MATURE_OR_UNSPECIFIED = {
    None,
    "Unknown",
    "Mature",
    "Mature 17+",
    "Rated M / Mature",
    "Rated M (Mature)",
}


def _candidate(
    state: SeriesRefreshState,
    archive: ArchiveMetadataReconciliation,
    conflicts: set[str],
    edits: Container[str],
) -> frozenset[str]:
    member = state.issues[0]
    if archive.identity_conflicts or any(d.code != "unmapped_content" for d in archive.diagnostics):
        return frozenset()
    if archive.files.comicinfo.diagnostics or archive.files.metroninfo.diagnostics:
        return frozenset()
    blocked = set(member.overrides)
    if member.baseline:
        blocked.update(o.field for o in member.baseline.origins if o.user_override)
    if "xml.AgeRating" in conflicts and all(
        k not in edits and k not in blocked and getattr(member.values, k) is None
        for k in ("age_rating", "content_rating")
    ):
        if not verified_metron_pair(state.series.identities, member.identities, archive):
            return frozenset()
        ci, mi = preserved_roots(archive.files)
        if ci.findtext("AgeRating") == "Mature 17+" and mi.findtext("AgeRating") == "Unknown":
            return frozenset({"issue.age_rating"})
    note = archive.comicinfo.issue.description
    if (
        "issue.description" not in conflicts
        or archive.files.metroninfo.entry_count
        or any(k in blocked or k in edits for k in ("description", "notes"))
        or not member.values.description
        or not note
        or not re.fullmatch(r"On-sale date from [^\n]{1,150} #[0-9]+\.", note)
        or member.values.notes not in (None, note)
        or not member.comicvine_id
        or not any(
            e.identity.namespace == IdentityNamespace.COMICVINE
            and e.identity in state.series.identities
            for e in archive.comicinfo.evidence
        )
    ):
        return frozenset()
    ci, _ = preserved_roots(archive.files)
    try:
        if document_notes(ci).prose not in (None, note):
            return frozenset()
    except UneditableNotesError:
        return frozenset()
    return frozenset({"issue.notes", "issue.description"})


async def verified_repairs(
    session: AsyncSession,
    state: SeriesRefreshState,
    archive: ArchiveMetadataReconciliation,
    conflicts: set[str],
    edits: Container[str],
) -> frozenset[str]:
    """No provider requests. Missing links or unavailable evidence leave the conflict visible."""
    member = state.issues[0]
    links = {r.namespace: r.external_id for r in member.identities}
    parents = {r.namespace: r.external_id for r in state.series.identities}
    if len(links) != len(member.identities) or len(parents) != len(state.series.identities):
        return frozenset()
    issue_id = links.get(IdentityNamespace.GCD)
    policy = next((p for p in state.policies if p.source == MetadataSource.GCD_LOCAL), None)
    if not (issue_id and policy and policy.enabled and not policy.configuration_status):
        return frozenset()
    repair = _candidate(state, archive, conflicts, edits)
    if not repair:
        return frozenset()
    try:
        snapshot = await active_snapshot(session)
        if not snapshot or snapshot.path != policy.settings.database_path:
            return frozenset()
        if "issue.age_rating" in repair:
            bindings = await editor_observations.issue_bindings(
                session, member.local_id, state.series.local_id
            )
            retained = await editor_observations.retained(session, bindings, ProviderIssueRead)
            cache = source_read_cache(session)
            for other in state.policies:
                if other.source not in (MetadataSource.METRON_API, MetadataSource.GCD_API_V2):
                    continue
                link = links.get(other.identity_namespace)
                if not link:
                    continue
                last = retained.get(other.source)
                if last is None and other.source in retained:
                    return frozenset()
                cached = (
                    await cache.peek_issue(other.source, other.revision, link) if cache else None
                )
                if cached and (not last or cached[0] > last[0]):
                    last = cached
                if last and last[1].content_rating not in _MATURE_OR_UNSPECIFIED:
                    return frozenset()
        await session.commit()
        result = await GcdLocalSource(snapshot).issue(issue_id)
        detail = result.data
        if (
            result.status != SourceStatus.OK
            or not detail
            or detail.source != MetadataSource.GCD_LOCAL
            or detail.external_id != issue_id
            or detail.series_external_id != parents.get(IdentityNamespace.GCD)
            or normalize_issue_number_text(detail.issue_number_text)
            != member.values.issue_number_text
            or archive.comicinfo.issue.issue_number_text != member.values.issue_number_text
        ):
            return frozenset()
        if "issue.notes" in repair:
            return (
                repair
                if detail.notes_choice == archive.comicinfo.issue.description
                else frozenset()
            )
        return repair if detail.content_rating in _MATURE_OR_UNSPECIFIED else frozenset()
    except (ValueError, MetadataSourceError):
        return frozenset()


def apply_repairs(
    issue: MetadataSnapshot,
    archive: ArchiveMetadataReconciliation,
    corrections: frozenset[str],
) -> MetadataSnapshot:
    """Retain the library synopsis and record the actual sources, without creating locks."""
    origins = {o.field: o for o in issue.origins}
    now = datetime.now(UTC)
    if "issue.notes" in corrections:
        values = issue.values.model_copy(update={"notes": archive.comicinfo.issue.description})
        if not issue.values.notes:
            origins["notes"] = FieldOrigin(
                field="notes",
                domain=field_domain(issue.entity_kind, "notes"),
                observed_at=now,
                source=MetadataSource.GCD_LOCAL,
            )
    elif "issue.age_rating" in corrections:
        values = issue.values.model_copy(
            update={
                "content_rating": ContentRating(
                    label="Mature 17+", classification=AgeClassification.MATURE
                ),
                "age_rating": SharedAgeRating.MATURE,
            }
        )
        for key in ("age_rating", "content_rating"):
            origins[key] = FieldOrigin(
                field=key,
                domain=field_domain(issue.entity_kind, key),
                observed_at=now,
                embedded_documents=("ComicInfo.xml",),
            )
    else:
        return issue
    return issue.model_copy(update={"values": values, "origins": tuple(origins.values())})


def repair_fields(corrections: frozenset[str]) -> frozenset[EditorXmlField]:
    fields: tuple[EditorXmlField, ...] = (
        "notes",
        "prices",
        "age_rating",
        "characters",
        "teams",
        "locations",
        "universes",
    )
    reviewed = frozenset(field for field in fields if f"issue.{field}" in corrections)
    if "issue.content_rating" in corrections:
        return reviewed | {"age_rating"}
    return reviewed
