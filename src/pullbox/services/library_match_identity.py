"""Read local matching evidence without treating provider IDs as overrides."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.core.exceptions import ValidationError
from pullbox.core.import_publication import merge_publication_evidence
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.name_matcher import NameMatcher
from pullbox.core.naming_identity import NamingIds
from pullbox.core.partial_issue import is_story_extract
from pullbox.core.source_metadata import SourceMetadataExtractor
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFileStorageMode
from pullbox.models.series import Series
from pullbox.services.download_identity import (
    FileIdentityError,
    embedded_matches,
    filename_matches,
    read_comic_identity,
)
from pullbox.services.import_content_inspection import inspect_import_content
from pullbox.services.import_editions import EDITION_MESSAGES, edition_observations
from pullbox.services.import_placement_edition import disagreement, file_facts, target_facts
from pullbox.services.manual_import_identity import VerifiedIdentities
from pullbox.services.naming_identity import naming_index, path_ids
from pullbox.services.search_matching import release_identifiers
from pullbox.services.series_rescan_identity import rescan_claims, rescan_targets

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.file_safety import FileSafetyInspection
    from pullbox.core.source_metadata import SourceMetadata
    from pullbox.models.library import LibraryFile
    from pullbox.services.archive_metadata_reconciliation import ArchiveMetadataReconciliation
    from pullbox.services.search_targets import IssueSearchTarget

ISSUE = MetadataEntityKind.ISSUE
SERIES = MetadataEntityKind.SERIES


@dataclass(frozen=True)
class MatchEvidence:
    path: Path
    metadata: SourceMetadata
    data: ArchiveMetadataReconciliation | None
    claims: tuple[ExternalIdentityRef, ...]
    releases: tuple[ExternalIdentityRef, ...]


def read_evidence(path: Path, inspection: FileSafetyInspection, limit: int) -> MatchEvidence:
    if is_story_extract(path.name):
        raise ValidationError("This file is a story extract, not a complete issue.")
    content = inspect_import_content(path, inspection, max_archive_size=limit)
    if content.get("file_safety"):
        raise ValidationError("Review the archive contents through Import before matching.")
    data = read_comic_identity(path, limit)
    metadata = SourceMetadataExtractor().from_archive_path(path)
    # Presence is an archive fact, independent of which fields the parser could use.
    metadata.diagnostics["has_comicinfo"] = bool(data and data.files.comicinfo.payload is not None)
    if metadata.diagnostics.get("identity_conflicts") or (data and data.identity_conflicts):
        raise ValidationError(
            "The provider IDs in this file or its folder disagree. Review the IDs."
        )
    merge_publication_evidence(metadata.diagnostics, content)
    claims = rescan_claims(data, metadata, VerifiedIdentities())
    releases: tuple[ExternalIdentityRef, ...] = ()
    if data and (metron := data.metroninfo.metron):
        releases = tuple(
            ExternalIdentityRef(IdentityNamespace.LOCG, ISSUE, ref.external_id)
            for ref in metron.release_references
        )
    return MatchEvidence(path, metadata, data, claims, releases)


async def _claims(
    session: AsyncSession, evidence: MatchEvidence, issue: Issue | None = None
) -> tuple[set[int], set[int]]:
    """Resolve verified owners (including legacy CV IDs), never creating provider links."""
    refs = evidence.claims
    hints = NamingIds(
        tuple(r for r in refs if r.entity_kind == SERIES),
        tuple(r for r in refs if r.entity_kind == ISSUE) + evidence.releases,
    )
    tags = path_ids(evidence.path)
    index = await naming_index(
        session,
        [hints, tags],
        series_ids=[issue.series_id] if issue else [],
        issue_ids=[issue.id] if issue else [],
    )
    # LOCG release references may be variants. Only known issue IDs are ownership evidence.
    claims = (*refs, *(ref for ref in evidence.releases if ref in index.owners))
    owners = {
        owner for ref in claims if ref.entity_kind == ISSUE for owner in index.owners.get(ref, ())
    }
    series = index.series_owners(hints) | index.series_owners(tags)
    if len(owners) > 1 or len(series) > 1:
        raise ValidationError(
            "The provider IDs identify different library records. Review the file."
        )
    if issue:
        for ref in claims:
            kind = ref.entity_kind
            if kind not in (ISSUE, SERIES):
                continue
            selected = issue.id if kind == ISSUE else issue.series_id
            known = index.saved.get((kind, selected), set())
            if index.owners.get(ref, set()) - {selected} or any(
                k.namespace == ref.namespace and k != ref for k in known
            ):
                raise ValidationError(
                    f"The {ref.namespace.value} {kind.value} ID {ref.external_id} conflicts "
                    "with the selected issue. Check the provider link."
                )
        if reason := index.conflict(tags, issue.series_id, issue.id, evidence=claims):
            raise ValidationError(reason)
    return owners, series


def _generated_name(file: LibraryFile, issue: Issue, evidence: MatchEvidence) -> bool:
    """A generated label repeats catalog data; never use it to override embedded conflicts."""
    snapshot = file.naming_snapshot or {}
    book = snapshot.get("issue")
    series = snapshot.get("series")
    return bool(
        file.storage_mode == LibraryFileStorageMode.MANAGED
        and snapshot.get("rename_enabled") is True
        and snapshot.get("target_file_name") == file.file_name
        and isinstance(series, dict)
        and series.get("id") == issue.series_id
        and isinstance(book, dict)
        and book.get("id") == issue.id
        and book.get("issue_number_text") == issue.effective_issue_number_text
        and issue.comicvine_id
        and book.get("comicvine_id") == issue.comicvine_id
        and evidence.data
        and any(
            e.identity.entity_kind == ISSUE
            and e.identity.namespace == IdentityNamespace.COMICVINE
            and e.identity.external_id == str(issue.comicvine_id)
            for e in evidence.data.evidence
        )
    )


async def verify_target(
    session: AsyncSession,
    evidence: MatchEvidence,
    issue: Issue,
    *,
    manual: bool,
    verified_file: LibraryFile | None,
) -> None:
    targets = await rescan_targets(session, issue.series_id, issue_id=issue.id)
    target = targets.get(issue.id)
    if not target:
        raise ValidationError("The selected issue changed. Reload and select it again.")
    owners, _ = await _claims(session, evidence, issue)
    generated = verified_file is not None and _generated_name(verified_file, issue, evidence)
    await _check_edition(
        session, evidence, target, exact=issue.id in owners, manual=manual, generated=generated
    )


async def _check_edition(
    session: AsyncSession,
    evidence: MatchEvidence,
    target: IssueSearchTarget,
    *,
    exact: bool,
    manual: bool,
    generated: bool = False,
) -> None:
    try:
        embedded = bool(evidence.data and embedded_matches(target, evidence.data, exact))
        named = not generated and filename_matches(
            target, evidence.path.name, proven=embedded or manual
        )
    except FileIdentityError as exc:
        raise ValidationError(
            f"{exc.reason} Review the issue and edition before matching."
        ) from exc
    if not (manual or named or embedded):
        raise ValidationError(
            "The series and issue could not be verified. Choose the issue manually."
        )
    observed = await edition_observations(session, {target.issue_id})
    wanted = target_facts(
        target.issue_type.value, target.issue_title, observed.get(target.issue_id, [])
    )
    facts = evidence.metadata.diagnostics.get("publication_evidence")
    if generated:
        for scheme, expected, _, code in release_identifiers(target, {evidence.path.name}):
            if code and code != expected:
                raise ValidationError(f"The filename {scheme} differs from the selected edition.")
        if isinstance(facts, dict):
            facts = {key: value for key, value in facts.items() if key != "filename"}
    offered = file_facts(facts)
    if reason := disagreement(wanted, offered):
        raise ValidationError(EDITION_MESSAGES[reason])


async def find_candidate(session: AsyncSession, evidence: MatchEvidence) -> Issue | None:
    """Do not discard an incompatible ID and retry by filename or choose the first run."""
    owners, series_ids = await _claims(session, evidence)
    if owners:
        return await session.get(Issue, next(iter(owners)))
    data = evidence.data
    title = evidence.metadata.series_name
    number = evidence.metadata.issue_number_text
    if data:
        title = data.comicinfo.series.title or data.metroninfo.series.title or title
        number = (
            data.comicinfo.issue.issue_number_text
            or data.metroninfo.issue.issue_number_text
            or number
        )
    if not number or not (title or series_ids):
        return None
    if not series_ids:
        key = NameMatcher.normalize(title or "")
        for sid, name, aliases in await session.execute(
            select(Series.id, Series.title, Series.alternate_names)
        ):
            if key and any(NameMatcher.normalize(n) == key for n in (name, *(aliases or []))):
                series_ids.add(sid)
    candidates = []
    for sid in series_ids:
        for target in (await rescan_targets(session, sid)).values():
            if number.casefold() != target.effective_issue_number_text.casefold() and not (
                target.verified_alternative and target.alternative_number == number
            ):
                continue
            try:
                await _check_edition(session, evidence, target, exact=False, manual=False)
            except ValidationError:
                continue
            candidates.append(target.issue_id)
    if len(candidates) != 1:
        return None
    return await session.get(Issue, candidates[0])
