"""Local evidence for Manual Matching. Never request provider data or modify a file."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from pullbox.core.exceptions import ValidationError
from pullbox.core.import_publication import ImportFacts
from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind
from pullbox.core.publication import publication_label
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile
from pullbox.services.library_match_identity import find_candidate
from pullbox.services.library_match_ownership import (
    STALE,
    assignment_statuses,
    check_selection,
    inspect_file,
)
from pullbox.services.manual_import_identity import verified_identities
from pullbox.services.naming_identity import path_ids
from pullbox.services.series_rescan_identity import rescan_targets
from pullbox.ui.formatters import format_publication_date

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.schemas.publication import PublicationFacts
    from pullbox.services.library_match_identity import MatchEvidence


_PROVIDERS = {
    IdentityNamespace.COMICVINE: "Comic Vine",
    IdentityNamespace.METRON: "Metron",
    IdentityNamespace.GCD: "GCD",
    IdentityNamespace.LOCG: "LOCG",
}


@dataclass(frozen=True)
class Selection:
    series: str
    publisher: str | None
    edition: str
    dates: tuple[str, ...]
    providers: tuple[str, ...]
    status: IssueStatus

    @property
    def available(self) -> bool:
        return self.status not in {IssueStatus.OWNED, IssueStatus.DOWNLOADING}


def _edition(facts: PublicationFacts) -> str:
    labels = [
        publication_label(value)
        for value in (
            facts.publication_type,
            facts.publishing_format,
            facts.issue_designation,
            *facts.edition_types,
            facts.binding,
            facts.construction,
        )
        if value
    ]
    if facts.volume_number is not None:
        labels.append(
            f"{publication_label(facts.volume_designation or 'volume')} {facts.volume_number}"
        )
    return " / ".join(dict.fromkeys(labels))


def _dates(issue: Issue) -> tuple[str, ...]:
    dates = []
    if published := issue.publication_date or issue.publication_date_iso:
        dates.append(f"Publication: {format_publication_date(published)}")
    if issue.release_date:
        dates.append(f"Cover: {format_publication_date(issue.release_date.isoformat())}")
    if issue.store_date:
        dates.append(f"Store: {format_publication_date(issue.store_date.isoformat())}")
    return tuple(dates)


async def issue_details(
    session: AsyncSession, series_id: int, issues: list[Issue]
) -> dict[int, Selection]:
    """Batch the same edition data used for identity verification, not one query per row."""
    if not issues:
        return {}
    targets = await rescan_targets(
        session, series_id, issue_id=issues[0].id if len(issues) == 1 else None
    )
    identities = await verified_identities(session, series_id)
    statuses = await assignment_statuses(session, issues)
    result = {}
    for issue in issues:
        target = targets.get(issue.id)
        if not target:
            continue
        providers = []
        for namespace, label in _PROVIDERS.items():
            external = identities.saved.get((MetadataEntityKind.ISSUE, issue.id, namespace))
            if namespace == IdentityNamespace.COMICVINE and issue.comicvine_id:
                external = str(issue.comicvine_id)
            if external:
                providers.append(f"{label} {external}")
        title = target.series_title
        if target.series_year:
            title += f" ({target.series_year})"
        edition = _edition(target.publication)
        if target.publication.conflicts:
            edition = " / ".join(filter(None, (edition, "Conflicting edition details")))
        result[issue.id] = Selection(
            title, target.publisher, edition, _dates(issue), tuple(providers), statuses[issue.id]
        )
    return result


def _file_rows(evidence: MatchEvidence) -> dict[str, str]:
    rows = {}
    if data := evidence.data:
        for member, values in (
            (data.files.comicinfo, data.comicinfo),
            (data.files.metroninfo, data.metroninfo),
        ):
            if member.payload is None:
                rows[member.name] = "Not present"
                continue
            series, issue = values.series, values.issue
            fragments = [
                series.title,
                f"#{issue.issue_number_text}" if issue.issue_number_text else None,
                str(series.year_start) if series.year_start else None,
                series.publisher,
                series.series_type,
                series.language,
            ]
            rows[member.name] = " / ".join(filter(None, fragments)) or "Present"
    tags = path_ids(evidence.path)
    for label, refs in (
        ("Issue IDs", [r for r in evidence.claims if r.entity_kind == MetadataEntityKind.ISSUE]),
        ("Series IDs", [r for r in evidence.claims if r.entity_kind == MetadataEntityKind.SERIES]),
        ("Release references", evidence.releases),
        ("Folder IDs", tags.series),
        ("Filename IDs", tags.file),
    ):
        if refs:
            rows[label] = ", ".join(
                dict.fromkeys(f"{_PROVIDERS[ref.namespace]} {ref.external_id}" for ref in refs)
            )
    facts = evidence.metadata.diagnostics.get("publication_evidence")
    if isinstance(facts, dict):
        for source in ("filename", "ComicInfo.xml", "MetronInfo.xml"):
            if isinstance(raw := facts.get(source), dict):
                label = _edition(ImportFacts.model_validate(raw))
                if label:
                    origin = "Filename" if source == "filename" else source
                    rows[f"{origin} edition"] = label
    return rows


@dataclass(frozen=True)
class Review:
    evidence: dict[str, str] | None = None
    query: str = ""
    issue: Issue | None = None
    selection: Selection | None = None
    problem: str = ""

    @property
    def reload_required(self) -> bool:
        return self.problem == STALE

    @property
    def ready(self) -> bool:
        return bool(self.selection and self.selection.available and not self.problem)


async def review_file(
    session: AsyncSession, file_id: int, revision: str, issue_id: int | None
) -> Review:
    file = await session.get(LibraryFile, file_id)
    if file is None:
        return Review(problem=STALE)
    try:
        inspected = await inspect_file(session, file, revision=revision)
    except ValidationError as exc:
        return Review(problem=exc.message)
    evidence = inspected.evidence
    rows = _file_rows(evidence)
    query = evidence.metadata.series_name or file.parsed_series or ""
    issue, selection = None, None
    try:
        if issue_id is not None:
            issue = await session.get(Issue, issue_id)
            if not issue:
                raise ValidationError("This issue is no longer available. Choose another issue.")
        else:
            issue = await find_candidate(session, evidence)
        if issue is not None:
            selection = (await issue_details(session, issue.series_id, [issue])).get(issue.id)
            await check_selection(session, file, issue, inspected, manual=True)
    except ValidationError as exc:
        return Review(rows, query, issue, selection, exc.message)
    return Review(rows, query, issue, selection)
