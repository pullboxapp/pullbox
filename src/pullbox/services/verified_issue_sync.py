"""Bound, offline evidence for automatic issue XML repairs."""

import asyncio
import re
from collections.abc import Container
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.archive_metadata_fields import comicinfo_credits, xml_credits
from pullbox.core.issue_notes import UneditableNotesError, document_notes
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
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
from pullbox.services.archive_metadata_binding import (
    ArchiveMetadataBindingError,
    ArchiveMetadataTarget,
    lock_archive_metadata_binding,
    require_unowned_metadata_file,
    revalidate_archive_metadata_target,
)
from pullbox.services.archive_metadata_preservation import comicinfo_only_rating, preserved_roots
from pullbox.services.archive_metadata_reconciliation import ArchiveMetadataReconciliation
from pullbox.services.archive_series_metadata import verified_count_pair, verified_metron_pair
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


RATING_REPAIRS = frozenset({"issue.age_rating", "issue.rating_label"})


def _verified_rating_evidence(
    state: SeriesRefreshState,
    archive: ArchiveMetadataReconciliation,
) -> bool:
    from pullbox.services.managed_appearance_sync import provider_managed

    member = state.issues[0]
    number = member.values.issue_number_text
    return bool(
        member.baseline
        and provider_managed(member.baseline, member, "content_rating")
        and number
        and archive.comicinfo.issue.issue_number_text == number
        and archive.metroninfo.issue.issue_number_text == number
        and not archive.files.comicinfo.diagnostics
        and not archive.files.metroninfo.diagnostics
        and all(d.code == "unmapped_content" for d in archive.diagnostics)
        and verified_count_pair(state.series.identities, member.identities, archive)
    )


def rating_review_note(
    state: SeriesRefreshState,
    archive: ArchiveMetadataReconciliation,
    left: str | None,
    right: str | None,
) -> str:
    """Explain a rating conflict without authorizing a selection or XML removal."""
    from pullbox.services.metadata_refresh_snapshot import can_supply_issue_field
    from pullbox.services.series_metadata_links import SOURCE_LABELS

    member = state.issues[0]
    approved = member.values.age_rating
    if member.file_rating_protected:
        note = member.file_rating_notice
        if member.legacy_rating_protected and approved and approved.labels == (left, right):
            if left is None:
                return note + " Choose MetronInfo.xml to keep this rating protected."
            return note + " Both XML files match. Choose either file to keep this rating protected."
        return note + " Review the saved choice before replacing it."
    if left != "Teen" or right not in {"Unknown", "Teen", "Teen Plus", None}:
        return ""
    saved = member.values.content_rating
    baseline = member.baseline
    if (
        saved
        and saved.file_rating == SharedAgeRating.TEEN_PLUS
        and saved.classification is None
        and saved.xml_choice is None
        and not approved
        and baseline
        and _verified_rating_evidence(state, archive)
    ):
        source = next(o.managed_source for o in baseline.origins if o.field == "content_rating")
        if (
            source
            and can_supply_issue_field(source, "content_rating")
            and any(ref.namespace == source.identity_namespace for ref in state.series.identities)
            and any(
                row.identity.namespace == source.identity_namespace
                and row.identity in member.identities
                for row in archive.metroninfo.evidence
            )
        ):
            return (
                f"Recommended: keep the library's Teen Plus rating from {SOURCE_LABELS[source]}. "
                "ComicInfo.xml cannot represent Teen Plus. Removing Teen requires confirmation."
            )
    if right == "Teen Plus" or (saved and saved.file_rating == SharedAgeRating.TEEN_PLUS):
        return "Teen and Teen Plus are different ratings. Choose which to keep."
    return ""


def _provider_rating_gap(
    state: SeriesRefreshState,
    archive: ArchiveMetadataReconciliation,
    edits: Container[str],
) -> frozenset[str]:
    """Only recover an attributed placeholder, never a user selection or age threshold."""
    member = state.issues[0]
    saved = member.values.content_rating
    if (
        not saved
        or saved.file_rating != SharedAgeRating.UNKNOWN
        or saved.xml_choice is not None
        or "content_rating" in edits
        or "age_rating" in edits
        or not _verified_rating_evidence(state, archive)
    ):
        return frozenset()
    ci, mi = preserved_roots(archive.files)
    pair = ci.findtext("AgeRating"), mi.findtext("AgeRating")
    approved = member.values.age_rating
    if (member.file_rating_protected and not approved) or (approved and pair != approved.labels):
        return frozenset()
    if comicinfo_only_rating(ci, mi):
        return frozenset({"issue.rating_label"})
    if pair == SharedAgeRating.MATURE.labels or (
        pair[0] in ("Everyone", "Teen") and pair[1] in (pair[0], "Unknown")
    ):
        return frozenset({"issue.age_rating"})
    return frozenset()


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
    if "xml.AgeRating" in conflicts and (gap := _provider_rating_gap(state, archive, edits)):
        return gap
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


async def save_verified_fields(
    session: AsyncSession,
    target: ArchiveMetadataTarget,
    issue: MetadataSnapshot,
    incoming: frozenset[str],
    digest: str | None,
) -> None:
    """Persist only verified fields when the comic needs no XML changes."""
    from pullbox.services.archive_metadata_publication import verified_source_digest
    from pullbox.services.import_file_edit_history import lock_import_file_history
    from pullbox.services.library_mutation_coordination import (
        lock_file_mutation_admission,
        require_no_archive_publication,
    )
    from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
    from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation

    binding = target.binding
    member = binding.metadata.issues[0]
    baseline = member.baseline
    rating = issue.values.content_rating
    if incoming:
        if not incoming <= {"description", "credits", "prices"} or not digest:
            raise ArchiveMetadataBindingError("approval_changed")
        baseline = baseline or MetadataSnapshot(
            entity_kind=issue.entity_kind, identities=member.identities, values=member.values
        )
    elif not baseline or not rating:
        raise ArchiveMetadataBindingError("approval_changed")
    await lock_file_mutation_admission(session)
    await ensure_no_active_import_file_mutation(session)
    await require_no_archive_publication(session, target.path, include_descendants=False)
    await lock_import_file_history(session, binding.library_file_id)
    await lock_archive_metadata_binding(session, binding)
    await require_unowned_metadata_file(session, binding.library_file_id)
    await revalidate_archive_metadata_target(session, target)
    row = await session.get(Issue, member.local_id)
    if not row:
        raise ArchiveMetadataBindingError("approval_changed")
    keys = incoming or frozenset({"content_rating", "age_rating"})
    origins = tuple(o for o in baseline.origins if o.field not in keys) + tuple(
        o for o in issue.origins if o.field in keys
    )
    values = baseline.values.model_copy(update={key: getattr(issue.values, key) for key in keys})
    updated = baseline.model_copy(update={"values": values, "origins": origins})
    if incoming:
        from pullbox.models import LibraryFile
        from pullbox.services.metadata_credits import write_issue_credits
        from pullbox.services.rescan_checksums import current_digest

        file = await session.get(LibraryFile, binding.library_file_id)
        if (
            not file
            or await current_digest(session, file) != digest
            or await verified_source_digest(target) != digest
        ):
            raise ArchiveMetadataBindingError("approval_changed")
        if "description" in keys:
            row.description = values.description
        if "credits" in keys:
            await write_issue_credits(session, {member.local_id: values.credits})
    else:
        assert rating
        row.content_rating = rating.label
        row.age_classification = rating.normalized
    await save_metadata_baselines(
        session,
        [MetadataBaselineWrite(member.local_id, updated, member.baseline_revision)],
        workflow="synchronize",
    )
    await asyncio.to_thread(target.check_unchanged)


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
    elif RATING_REPAIRS.intersection(corrections):
        ci, mi = preserved_roots(archive.files)
        label = ci.findtext("AgeRating")
        assert label
        rating = ContentRating(label=label)
        keys = ["content_rating"]
        if "issue.age_rating" in corrections:
            classification = rating.normalized
            assert classification in (
                AgeClassification.MATURE,
                AgeClassification.TEEN,
                AgeClassification.EVERYONE,
            )
            rating = ContentRating(label=label, classification=classification)
            values = values.model_copy(update={"age_rating": classification.file_rating})
            keys.append("age_rating")
        values = values.model_copy(update={"content_rating": rating})
        documents = (
            ("ComicInfo.xml",)
            if mi.findtext("AgeRating") in (None, "Unknown")
            else ("ComicInfo.xml", "MetronInfo.xml")
        )
        for key in keys:
            if key in origins and origins[key].user_override:
                continue
            origins[key] = FieldOrigin(
                field=key,
                domain=field_domain(issue.entity_kind, key),
                observed_at=now,
                embedded_documents=documents,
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
