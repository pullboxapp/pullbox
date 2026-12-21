"""Publication evidence for a review decision, never a new identity or a metadata edit."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from pullbox.core.import_publication import publication_hint
from pullbox.core.publication import comicvine_label
from pullbox.models.issue import Issue
from pullbox.models.issue_edition import IssueEdition
from pullbox.models.series import Series
from pullbox.services.import_editions import EDITION_MESSAGES, owned_editions
from pullbox.services.publication_classification import import_publications

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.import_job import ImportedFile
    from pullbox.providers.base import IssueSummary

_FILE_SOURCES = {
    "filename": "Filename",
    "ComicInfo.xml": "ComicInfo.xml",
    "MetronInfo.xml": "MetronInfo.xml",
    "series.json": "series.json",
    "series.json:pullbox": "series.json (saved)",
    "cvinfo": "cvinfo",
    "folder": "Folder",
    "source_layout": "Folder layout",
}
_PROVIDERS = {
    "comicvine_local_issue": "Comic Vine Local",
    "comicvine_api_issue": "Comic Vine API",
    "metron_api_issue": "Metron",
    "gcd_local_issue": "GCD Local",
    "gcd_api_v2_issue": "GCD API",
    "locg_issue": "LOCG",
}


@dataclass(frozen=True)
class EditionLine:
    source: str
    publication: str
    binding: str
    volume: str

    @property
    def description(self) -> str:
        return " · ".join(value for value in (self.publication, self.binding, self.volume) if value)


@dataclass(frozen=True)
class EditionChoice:
    lines: list[EditionLine]
    owned: bool

    @property
    def evidence(self) -> dict[str, Any]:
        # The signed review must expire if the edition or ownership changes.
        return {"owned": self.owned, "labels": [[r.source, r.description] for r in self.lines]}


def edition_reason(file: ImportedFile) -> str | None:
    reason = (file.diagnostics or {}).get("conflict_type")
    return reason if isinstance(reason, str) and reason in EDITION_MESSAGES else None


def _label(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return value.replace("_", " ").capitalize().replace("One shot", "One-shot")


def _line(source: str, facts: dict[str, Any]) -> EditionLine:
    kinds = facts.get("edition_types") or ()
    publication = ", ".join(_label(k) for k in kinds) or _label(
        facts.get("issue_designation")
        or facts.get("publishing_format")
        or facts.get("publication_type")
    )
    bindings = facts.get("binding_options") or [facts.get("binding")]
    binding = " / ".join(_label(b) for b in bindings if b)
    volume = ""
    if number := facts.get("volume_number"):
        volume = f"{_label(facts.get('volume_designation')) or 'Volume'} {number}"
    return EditionLine(source, publication, binding, volume)


def file_edition_lines(file: ImportedFile) -> list[EditionLine]:
    if not edition_reason(file):
        return []
    evidence = (file.diagnostics.get("source_metadata") or {}).get("publication_evidence") or {}
    rows = []
    for key, source in _FILE_SOURCES.items():
        if isinstance(facts := evidence.get(key), dict):
            if key == "series.json:pullbox" and facts == evidence.get("series.json"):
                continue
            row = _line(source, facts)
            if row.description:
                rows.append(row)
    return rows


def _catalog(source: str, kind: str, title: str | None) -> list[EditionLine]:
    # A book ordinal must come from a label, not the issue number or series year.
    facts = publication_hint(kind or "", label=True).facts.model_dump(exclude_defaults=True)
    if label := comicvine_label(title):
        title_facts = publication_hint(label, label=True).facts.model_dump(exclude_defaults=True)
        if any(
            key in facts and key in title_facts and facts[key] != title_facts[key]
            for key in ("binding", "volume_number", "edition_types")
        ):
            return [_line(source, facts), _line("Issue title", title_facts)]
        facts.update(title_facts)
    line = _line(source, facts)
    if not line.description:
        return [EditionLine(source, "Issue" if kind == "issue" else _label(kind), "", "")]
    return [line]


async def library_editions(
    session: AsyncSession, issues: Sequence[Issue]
) -> dict[int, EditionChoice]:
    """Read the current library and verified issue-level facts once per page."""
    ids = {issue.id for issue in issues}
    if not ids:
        return {}
    observations = await import_publications(session, ids, include_series=False)
    formats = dict(
        (
            await session.execute(
                select(IssueEdition.issue_id, IssueEdition.edition_format).where(
                    IssueEdition.issue_id.in_(ids),
                    IssueEdition.edition_key == "library",
                    IssueEdition.edition_format.is_not(None),
                )
            )
        ).all()
    )
    owned = await owned_editions(session, ids)
    choices = {}
    for issue in issues:
        lines = _catalog("Library", formats.get(issue.id) or issue.issue_type.value, issue.title)
        for source, facts in sorted(observations.get(issue.id, {}).items()):
            row = _line(_PROVIDERS.get(source, "Provider"), facts)
            if row.description:
                lines.append(row)
        if copy := owned.get(issue.id):
            row = _line("Owned copy", copy)
            if row.description:
                lines.append(row)
        choices[issue.id] = EditionChoice(lines, issue.id in owned)
    return choices


async def comicvine_editions(
    session: AsyncSession, cv_id: int, summaries: Sequence[IssueSummary]
) -> dict[str, EditionChoice]:
    choices = {}
    for offset in range(0, len(summaries), 250):
        page = summaries[offset : offset + 250]
        ids = [int(s.provider_id) for s in page if s.provider_id and s.provider_id.isdecimal()]
        local = (
            (
                await session.scalars(
                    select(Issue)
                    .join(Series)
                    .where(Series.comicvine_id == cv_id, Issue.comicvine_id.in_(ids))
                )
            ).all()
            if ids
            else []
        )
        saved = await library_editions(session, local)
        by_cv = {str(i.comicvine_id): saved[i.id] for i in local}
        for item in page:
            rows = _catalog("Comic Vine", item.issue_type, item.title)
            library = by_cv.get(item.provider_id)
            choices[item.provider_id] = EditionChoice(
                rows + library.lines if library else rows, library.owned if library else False
            )
    return choices


def edition_scope(
    scope: str, cv_id: int, item: IssueSummary, choice: EditionChoice
) -> dict[str, Any]:
    return {
        "action": "review-edition",
        "scope": scope,
        "series": cv_id,
        "issue": item.provider_id,
        "number": item.issue_number_text or str(item.issue_number),
        "title": item.title,
        "edition": choice.evidence,
    }
