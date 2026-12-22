"""Resolve the publication of a matched copy, without editing its catalog records."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pullbox.core.exceptions import ValidationError
from pullbox.core.import_file_edition import FilePublication
from pullbox.core.import_publication import publication_hint
from pullbox.core.publication import comicvine_label
from pullbox.models.issue import IssueType
from pullbox.schemas.publication import PublicationFacts
from pullbox.services.import_editions import _bindings, _editions, _numbers, edition_observations

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.import_job import ImportedFile
    from pullbox.models.issue import Issue


type Facts = dict[str, Any]
_FILE_LABELS = ("ComicInfo.xml", "MetronInfo.xml", "filename")


def _hint(value: str) -> Facts:
    return publication_hint(value, label=True).facts.model_dump(mode="json", exclude_defaults=True)


def target_facts(kind: str, title: str | None, observations: list[Facts]) -> list[Facts]:
    facts = list(observations)
    if label := comicvine_label(title):
        facts.append(_hint(label))
    if kind != "issue":
        legacy = _hint(kind)
        if _bindings(facts):
            legacy.pop("binding", None)
        facts.append(legacy)
    return facts


def file_facts(evidence: object) -> list[Facts]:
    # A folder, a series default, and an issue number are not printing evidence.
    if not isinstance(evidence, dict):
        return []
    return [facts for source in _FILE_LABELS if isinstance(facts := evidence.get(source), dict)]


def disagreement(target: list[Facts], source: list[Facts]) -> str | None:
    if len(_bindings([*target, *source])) > 1:
        return "edition_binding_conflict"
    if len(_numbers([*target, *source])) > 1:
        return "edition_volume_conflict"
    offered, wanted = _editions(source), _editions(target)
    if offered and wanted and offered.isdisjoint(wanted):
        return "edition_format_conflict"
    return None


def resolve_publication(
    iid: int, kind: IssueType, target: list[Facts], source: list[Facts], *, reviewed: bool
) -> FilePublication | None:
    """Prefer the chosen issue. Never guess a binding or volume from conflicting labels."""
    if not reviewed and disagreement(target, source):
        raise ValidationError("The edition changed after matching. Review this file again.")
    rows = target + source
    values: Facts = {}
    for key in PublicationFacts.model_fields:
        if key in {"edition_types", "distribution"}:
            continue
        for group in (target, source):
            if key == "binding" and len(_bindings(group)) > 1:
                break
            candidates = {row[key] for row in group if row.get(key)}
            if candidates:
                if len(candidates) == 1:
                    values[key] = next(iter(candidates))
                elif key == "binding" and "trade_paperback" in candidates:
                    values[key] = "trade_paperback"
                break
    editions = target if reviewed and _editions(target) else rows
    types = tuple(dict.fromkeys(t for row in editions for t in row.get("edition_types", ())))
    if types:
        values["edition_types"] = types
    distribution = tuple(dict.fromkeys(t for row in rows for t in row.get("distribution", ())))
    if distribution:
        values["distribution"] = distribution
    if not values and not reviewed:
        return None
    if kind in {IssueType.ISSUE, IssueType.VOLUME, IssueType.TPB, IssueType.HC}:
        physical = values.get("binding")
        if "omnibus" in types:
            kind = IssueType.OMNIBUS
        elif "compendium" in types:
            kind = IssueType.COMPENDIUM
        elif "original_graphic_novel" in types:
            kind = IssueType.OGN
        elif "graphic_novel" in (values.get("publication_type"), values.get("publishing_format")):
            kind = IssueType.GN
        elif values.get("publishing_format") == "one_shot":
            kind = IssueType.ONE_SHOT
        elif physical == "hardcover":
            kind = IssueType.HC
        elif physical == "trade_paperback":
            kind = IssueType.TPB
    return FilePublication(issue_id=iid, reviewed=reviewed, issue_type=kind, **values)


async def placement_publication(
    session: AsyncSession, file: ImportedFile, issue: Issue
) -> FilePublication | None:
    diagnostics = file.diagnostics or {}
    assignment = diagnostics.get("manual_file_assignment") or {}
    reviewed = bool(assignment.get("edition_review"))
    evidence = (diagnostics.get("source_metadata") or {}).get("publication_evidence") or {}
    source = file_facts(evidence)
    if (
        not reviewed
        and not source
        and issue.issue_type == IssueType.ISSUE
        and not comicvine_label(issue.title)
    ):
        return None
    saved = await edition_observations(session, {issue.id})
    target = target_facts(issue.issue_type.value, issue.title, saved.get(issue.id, []))
    if reviewed:
        expected = assignment.get("publication_target")
        if expected != target:
            raise ValidationError(
                "The confirmed edition changed. Review this file again before importing."
            )
    return resolve_publication(issue.id, issue.issue_type, target, source, reviewed=reviewed)
