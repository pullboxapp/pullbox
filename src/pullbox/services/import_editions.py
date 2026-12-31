"""Edition safeguards for automatic imports. These checks never assign ownership."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from pullbox.core.import_file_edition import saved_publication
from pullbox.core.import_publication import explicit_standard_issue, publication_hint
from pullbox.core.issue_numbers import format_issue_number
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.naming import DEFAULT_COLLECTION_NON_STANDARD_FILE_TEMPLATE
from pullbox.core.publication import binding_options, comicvine_label
from pullbox.core.type_semantics import TypeFamily, issue_type_family, series_type_family
from pullbox.models.issue import Issue, IssueType
from pullbox.models.issue_edition import IssueEdition
from pullbox.models.library import LibraryFile, LibraryFileStorageMode
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.models.series import Series, SeriesType
from pullbox.services.publication_classification import import_publications

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.source_metadata import SourceMetadata
    from pullbox.services.import_file_match_candidates import FileMatchCandidate

EDITION_MESSAGES = {
    "edition_binding_conflict": (
        "Binding labels disagree. Hardcover and paperback editions, including different "
        "paperback formats, are separate. Review the file and choose the correct edition."
    ),
    "edition_volume_conflict": "Book or volume numbers disagree. Verify the edition.",
    "edition_format_conflict": "Publication formats disagree. Review the edition before matching.",
    "edition_ambiguous": "More than one edition is possible. Choose the correct edition.",
    "edition_unverified": "Could not verify the edition. Check the issue and its provider links.",
}

type Facts = dict[str, Any]


def _bindings(records: Iterable[Facts]) -> set[str]:
    result = set()
    for record in records:
        values = record.get("binding_options") or [record.get("binding")]
        for value in values:
            if value in {"paperback", "softcover"}:
                result.add("paperback")
            elif value in {"hardcover", "trade_paperback", "mass_market_paperback"}:
                result.add(value)
    return result


def _editions(records: Iterable[Facts]) -> set[str]:
    return {
        kind
        for record in records
        for kind in record.get("edition_types", ())
        if kind in {"original_graphic_novel", "compendium", "omnibus"}
    }


def _numbers(records: Iterable[Facts]) -> set[int]:
    return {record["volume_number"] for record in records if record.get("volume_number")}


@dataclass(slots=True)
class EditionIndex:
    observations: dict[int, list[Facts]] = field(default_factory=dict)
    generated_names: dict[int, str] = field(default_factory=dict)
    competing: set[str] = field(default_factory=set)
    unverified: set[int] = field(default_factory=set)
    catalog: dict[str, dict[int | None, str | None]] = field(default_factory=dict)
    catalog_formats: dict[int, str] = field(default_factory=dict)


def _generated_title(snapshot: Facts, path: str, issue: Issue) -> bool:
    """Only a saved placement proves that the ordinal slot is a library number."""
    title = issue.title
    saved = snapshot.get("issue")
    templates = snapshot.get("templates")
    if not title or not isinstance(saved, dict) or not isinstance(templates, dict):
        return False
    return (
        snapshot.get("rename_enabled") is True
        and snapshot.get("target_path") == path
        and snapshot.get("target_file_name") == Path(path).name
        and snapshot.get("template_key") == "non_standard_file_template"
        and templates.get("non_standard_file_template")
        == DEFAULT_COLLECTION_NON_STANDARD_FILE_TEMPLATE
        and saved.get("issue_number_text") == issue.effective_issue_number_text
        and saved.get("title") == title
        and Path(path).stem.endswith(" - " + title.replace("/", " - "))
    )


async def edition_observations(session: AsyncSession, ids: set[int]) -> dict[int, list[Facts]]:
    if not ids:
        return {}
    observations = await import_publications(session, ids, include_series=False)
    result = {iid: [rows[k] for k in sorted(rows)] for iid, rows in observations.items()}
    formats = await session.execute(
        select(IssueEdition.issue_id, IssueEdition.edition_format).where(
            IssueEdition.issue_id.in_(ids),
            IssueEdition.edition_key == "library",
            IssueEdition.edition_format.is_not(None),
        )
    )
    for iid, label in formats:
        if label:
            result.setdefault(iid, []).insert(
                0,
                publication_hint(label, label=True).facts.model_dump(
                    mode="json", exclude_defaults=True
                ),
            )
    return result


async def owned_editions(session: AsyncSession, ids: set[int]) -> dict[int, Facts | None]:
    """An owned file need not have edition evidence (for example, legacy imports)."""
    rows = await session.execute(
        select(LibraryFile.issue_id, LibraryFile.naming_snapshot["publication"]).where(
            LibraryFile.issue_id.in_(ids)
        )
    )
    result: dict[int, Facts | None] = {}
    for iid, raw in rows:
        if iid is not None:
            placed = saved_publication({"publication": raw}, iid)
            result[iid] = (
                placed.model_dump(
                    mode="json",
                    exclude={"issue_id", "issue_type", "reviewed"},
                    exclude_defaults=True,
                )
                if placed
                else None
            )
    return result


async def load_edition_index(
    session: AsyncSession, series: Series | None, issues: Iterable[Issue]
) -> EditionIndex:
    """Read evidence for the target page, not one query per candidate or archive."""
    result = EditionIndex()
    by_id = {issue.id: issue for issue in issues}
    if not by_id or series is None:
        return result
    result.observations = await edition_observations(session, set(by_id))
    for iid, copy in (await owned_editions(session, set(by_id))).items():
        if copy:
            result.observations.setdefault(iid, []).append(copy)

    books = [
        i
        for i in by_id.values()
        if series_type_family(series.series_type) == TypeFamily.COLLECTION
        or issue_type_family(i.issue_type) == TypeFamily.COLLECTION
        or _bindings(result.observations.get(i.id, ()))
    ]
    if not books:
        return result
    result.unverified = {i.id for i in books if i.comicvine_id is None}
    if result.unverified:
        verified = select(IssueExternalIdentity.issue_id).where(
            IssueExternalIdentity.issue_id.in_(result.unverified),
            IssueExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
        )
        result.unverified.difference_update(await session.scalars(verified))
    peers = (
        select(Issue.issue_number_text)
        .join(Series, Series.id == Issue.series_id)
        .where(
            Series.id != series.id,
            func.lower(Series.title) == series.title.lower(),
            Series.year_start == series.year_start,
            Issue.issue_number_text.in_([i.effective_issue_number_text for i in books]),
        )
        .distinct()
    )
    result.competing.update(await session.scalars(peers))
    candidates = [
        i.id
        for i in books
        if i.title and (len(binding_options(i.title)) > 1 or comicvine_label(i.title))
    ]
    if candidates:
        rows = await session.execute(
            select(LibraryFile.issue_id, LibraryFile.file_path, LibraryFile.naming_snapshot).where(
                LibraryFile.issue_id.in_(candidates),
                LibraryFile.storage_mode == LibraryFileStorageMode.MANAGED,
            )
        )
        for file_issue_id, path, snapshot in rows:
            if (
                file_issue_id is not None
                and isinstance(snapshot, dict)
                and _generated_title(snapshot, path, by_id[file_issue_id])
            ):
                result.generated_names[file_issue_id] = path
    return result


def edition_conflict(reason: str) -> dict[str, Any]:
    return {
        "kind": "metadata_conflict",
        "conflict_type": reason,
        "preserve_series_match": True,
        "rejection_reason": EDITION_MESSAGES[reason],
    }


def _source_facts(source: SourceMetadata) -> dict[str, Facts]:
    raw = source.diagnostics.get("publication_evidence")
    evidence = (
        {k: v for k, v in raw.items() if isinstance(v, dict)} if isinstance(raw, dict) else {}
    )
    if "filename" not in evidence and not explicit_standard_issue(source.original_title):
        evidence["filename"] = publication_hint(source.original_title).facts.model_dump(
            exclude_defaults=True
        )
    return {
        key: val
        for key, val in evidence.items()
        if key in {"filename", "ComicInfo.xml", "MetronInfo.xml"}
    }


def select_catalog_edition(
    candidate: FileMatchCandidate,
    source: SourceMetadata,
    index: EditionIndex,
    exact_number: str | None,
) -> FileMatchCandidate | None:
    """Never let provider row order break a tie between book editions."""
    if (
        candidate.method == "comicvine_id"
        or candidate.target_issue_number is None
        or not index.catalog
    ):
        return candidate
    number = exact_number if candidate.method == "issue_number" else None
    number = number or format_issue_number(candidate.target_issue_number)
    options = index.catalog.get(number, {})
    if len(options) < 2:
        return candidate
    if candidate.method != "issue_number":
        return None
    wanted = _bindings(_source_facts(source).values())
    choices = []
    for provider_id, title in options.items():
        if provider_id is None:
            return None
        bindings = binding_options(comicvine_label(title)) | binding_options(
            index.catalog_formats.get(provider_id)
        )
        normalized = _bindings([{"binding_options": bindings}])
        if len(normalized) != 1:
            return None
        if wanted == normalized:
            choices.append((provider_id, title))
    if len(choices) != 1:
        return None
    provider_id, title = choices[0]
    return replace(candidate, matched_issue_cv_id=provider_id, target_issue_title=title)


def check_edition(
    candidate: FileMatchCandidate,
    source: SourceMetadata,
    series: Series | None,
    index: EditionIndex,
) -> tuple[FileMatchCandidate | None, dict[str, Any] | None]:
    """Veto contradictions after identity checks, including trusted ID shortcuts."""
    issue = candidate.matched_issue
    exact = candidate.method in {"comicvine_id", "metron_id", "gcd_id"}
    evidence = _source_facts(source)
    name = evidence.pop("filename", {})
    file_facts = list(evidence.values())
    target = list(index.observations.get(issue.id, ())) if issue else []
    title = issue.title if issue else candidate.target_issue_title
    if candidate.matched_issue_cv_id is not None and (
        kind := index.catalog_formats.get(candidate.matched_issue_cv_id)
    ):
        target.append(publication_hint(kind, label=True).facts.model_dump())
    label_volume = None
    if candidate.synthetic_issue_type is None and (label := comicvine_label(title)):
        facts = publication_hint(label, label=True).facts
        label_volume = facts.volume_number
        target.append(facts.model_dump())
    if (
        issue
        and exact
        and index.generated_names.get(issue.id) == source.source_path
        and source.source_path
    ):
        # The title of a combined HC/TPB listing is not evidence of either binding.
        if len(binding_options(title)) > 1 and name.get("binding_options"):
            name = {**name, "binding_options": (), "binding": None}
        if (
            series
            and series.issue_count == 1
            and name.get("volume_number") == issue.issue_number
            and label_volume is not None
        ):
            name = {**name, "volume_number": None}
    file_facts.append(name)
    if len(_numbers(file_facts) | _numbers(target)) > 1:
        return None, edition_conflict("edition_volume_conflict")
    incoming, expected = _editions(file_facts), _editions(target)
    if incoming and expected and incoming.isdisjoint(expected):
        return None, edition_conflict("edition_format_conflict")
    offered, wanted = _bindings(file_facts), _bindings(target)
    if not wanted and issue and issue.issue_type in {IssueType.HC, IssueType.TPB}:
        wanted = {"hardcover" if issue.issue_type == IssueType.HC else "trade_paperback"}
    if not wanted and series and series.series_type in {SeriesType.HARDCOVER, SeriesType.TPB}:
        wanted = {"hardcover" if series.series_type == SeriesType.HARDCOVER else "trade_paperback"}
    if len(offered | wanted) > 1:
        if "paperback" in offered | wanted and "hardcover" not in offered | wanted:
            return None, edition_conflict("edition_ambiguous")
        return None, edition_conflict("edition_binding_conflict")
    if issue and not exact and not (offered and wanted):
        if issue.effective_issue_number_text in index.competing:
            return None, edition_conflict("edition_ambiguous")
        if issue.id in index.unverified:
            return None, edition_conflict("edition_unverified")
    return candidate, None
