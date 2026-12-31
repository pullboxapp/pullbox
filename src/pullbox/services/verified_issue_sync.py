"""Bound, offline evidence for automatic issue XML repairs."""

import re
from collections.abc import Container
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.archive_metadata_fields import comicinfo_credits, xml_credits
from pullbox.core.issue_notes import UneditableNotesError, document_notes
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.core.metroninfo_schema import metron_credit_roles
from pullbox.models import CreatorCredit, CreatorProfile, Issue
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.schemas.issue_metadata_editor import EditorXmlField
from pullbox.schemas.metadata_credits import MetadataCredit, parse_credits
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
                    await cache.peek_issue(other.source, other.cache_revision, link)
                    if cache
                    else None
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


async def verified_file_credits(
    session: AsyncSession,
    state: SeriesRefreshState,
    archive: ArchiveMetadataReconciliation,
    issue: MetadataSnapshot,
) -> tuple[MetadataCredit, ...]:
    """Keep exact ComicInfo billings corroborated by this issue's registry, or none."""
    from pullbox.services.creator_profiles import verified_credits
    from pullbox.services.creator_registry import LEGACY_CV
    from pullbox.services.issue_file_metadata_review import _billing, identified_comicinfo
    from pullbox.services.managed_appearance_sync import provider_managed

    member = state.issues[0]
    saved, embedded = issue.values.credits, archive.comicinfo.issue.credits
    if (
        not saved
        or not embedded
        or not member.baseline
        or not provider_managed(member.baseline, member, "credits")
        or any(o.field == "credits" and o.user_override for o in issue.origins)
        or saved != member.values.credits
        or archive.files.legacy_artist_projection
        or not identified_comicinfo(state, archive, issue)
        or any(not c.role or "," in c.name for c in (*saved, *embedded))
    ):
        return ()
    projected = _billing(comicinfo_credits(saved, existing=embedded))
    actual = _billing(embedded)
    extra = actual - projected
    # A replacement (including two spellings of one person's name) isn't additive.
    if not extra or {r for _, r in extra} & {r for _, r in projected - actual}:
        return ()
    try:
        additions = tuple(MetadataCredit(name=n, role=r) for n, r in sorted(extra))
        merged = parse_credits((*saved, *additions))
    except ValueError:
        return ()
    rendered = xml_credits(merged)
    if (
        len({c.name.casefold() for c in merged}) != len(merged)
        or not {r.title() for _, r in _billing(rendered)} <= set(metron_credit_roles())
        or _billing(comicinfo_credits(merged, existing=embedded)) != actual | projected
    ):
        return ()
    if archive.files.metroninfo.entry_count:
        previous = archive.metroninfo.issue.credits
        if previous != rendered and (
            previous or preserved_roots(archive.files)[1].find("Credits") is not None
        ):
            return ()

    rows = await session.execute(
        verified_credits()
        .where(
            Issue.id == member.local_id,
            CreatorCredit.source != LEGACY_CV,
            CreatorCredit.scope.in_(("issue", "story", "cover")),
            CreatorCredit.credited_as.in_({n for n, _ in extra}),
        )
        .with_only_columns(
            CreatorProfile.namespace,
            CreatorCredit.profile_id,
            CreatorCredit.credited_as,
            CreatorCredit.role,
            CreatorCredit.scope,
        )
        .distinct()
    )
    supported = set()
    profiles: dict[tuple[str, str], int] = {}
    for namespace, profile, name, role, scope in rows:
        if profiles.setdefault((namespace, name), profile) != profile:
            return ()
        # A cover penciller is not an interior penciller. Do not infer roles,
        # promote variant billing, or match against aliases or profile names.
        if (scope == "cover") == (role == "cover"):
            supported.add((name, role))
    return additions if extra <= supported else ()


def apply_repairs(
    issue: MetadataSnapshot,
    archive: ArchiveMetadataReconciliation,
    corrections: frozenset[str],
    file_credits: tuple[MetadataCredit, ...] = (),
) -> MetadataSnapshot:
    """Retain the library synopsis and record the actual sources, without creating locks."""
    origins = {o.field: o for o in issue.origins}
    now = datetime.now(UTC)
    values = issue.values
    if file_credits:
        values = values.model_copy(
            update={"credits": parse_credits((*(values.credits or ()), *file_credits))}
        )
        origins["credits"] = FieldOrigin(
            field="credits",
            domain=field_domain(issue.entity_kind, "credits"),
            observed_at=now,
            embedded_documents=("ComicInfo.xml",),
        )
    if "issue.notes" in corrections:
        values = values.model_copy(update={"notes": archive.comicinfo.issue.description})
        if not issue.values.notes:
            origins["notes"] = FieldOrigin(
                field="notes",
                domain=field_domain(issue.entity_kind, "notes"),
                observed_at=now,
                source=MetadataSource.GCD_LOCAL,
            )
    elif "issue.age_rating" in corrections:
        values = values.model_copy(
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
    elif not file_credits:
        return issue
    return issue.model_copy(update={"values": values, "origins": tuple(origins.values())})


def repair_fields(corrections: frozenset[str]) -> frozenset[EditorXmlField]:
    fields: tuple[EditorXmlField, ...] = (
        "notes",
        "prices",
        "story_titles",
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
