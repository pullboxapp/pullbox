"""Target issue lookup helpers for import file matching."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy import select as sa_select

from pullbox.core.exceptions import ImportProviderDegradedError
from pullbox.core.issue_numbers import (
    format_issue_number,
    normalize_issue_number_queries,
    normalize_issue_number_text,
)
from pullbox.core.naming import detect_issue_type
from pullbox.core.release_parser import parse_release_title
from pullbox.core.source_metadata import volume_subtitle_hint_from_filename
from pullbox.models.issue import Issue, IssueType
from pullbox.models.library import LibraryFile
from pullbox.models.series import Series
from pullbox.providers.base import IssueSummary
from pullbox.services.catalog.contract import CatalogError
from pullbox.services.catalog.lookup import CatalogLookupService
from pullbox.services.import_editions import EditionIndex, load_edition_index
from pullbox.services.import_embedded_title_match import embedded_issue_number_title_match
from pullbox.services.import_file_issue_signals import (
    candidate_issue_number,
    candidate_issue_number_text,
)
from pullbox.services.import_known_cv_match import explicit_provider_method
from pullbox.services.naming_identity import NamingIndex

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.import_job import ImportedFile, ImportedSeries
    from pullbox.providers.base import IssueMetadata, MetadataProvider
    from pullbox.services.import_mylar_native_identity import NativeIdentityOwner


FileMatchTargetEntry = tuple[int | None, int | None, bool, Issue | None, str | None]
_FULL_SERIES_FETCH_ISSUE_COUNT_LIMIT = 250
PROVIDER_ZERO_ISSUE_PLACEHOLDER_KIND = "provider_zero_issue_placeholder"
PROVIDER_ZERO_ISSUE_PLACEHOLDER_METHOD = "provider_zero_issue_single_issue"
PROVIDER_MISSING_ISSUE_PLACEHOLDER_KIND = "provider_missing_issue_placeholder"
PROVIDER_MISSING_ISSUE_PLACEHOLDER_METHOD = "import_reconcile_provisional_issue"
_PLACEHOLDER_ISSUE_TYPES = frozenset({IssueType.ONE_SHOT, IssueType.SPECIAL})
_TRUSTED_SERIES_MATCH_METHODS = frozenset({"mylar3_cv_id", "comicinfo_cv_id", "folder_cv_id"})
_TRUSTED_IDENTITY_SIGNALS = frozenset({"mylar3", "comicinfo", "sidecar"})


@dataclass(slots=True)
class FileMatchTargetIndex:
    """Issue lookup maps used while matching imported files."""

    cv_id_map: dict[int, FileMatchTargetEntry] = field(default_factory=dict)
    provider_id_map: dict[tuple[str, str], FileMatchTargetEntry] = field(default_factory=dict)
    series_provider_ids: set[tuple[str, str]] = field(default_factory=set)
    exact_number_map: dict[str, FileMatchTargetEntry] = field(default_factory=dict)
    number_map: dict[float, FileMatchTargetEntry] = field(default_factory=dict)
    synthetic_issue_types: dict[float, IssueType] = field(default_factory=dict)
    synthetic_issue_titles: dict[float, str | None] = field(default_factory=dict)
    provisional_issue_numbers: set[float] = field(default_factory=set)
    provisional_exact_types: dict[str, IssueType] = field(default_factory=dict)
    existing_series: Series | None = None
    issue_entries: list[tuple[Issue, bool]] = field(default_factory=list)
    cached_issue_metadata: dict[int, IssueMetadata] = field(default_factory=dict)
    # Missing IDs map to None; IDs from a different volume map to that volume.
    unavailable_local_issue_ids: dict[int, str | None] = field(default_factory=dict)
    mylar_native_owners: dict[tuple[str, str, str], NativeIdentityOwner] = field(
        default_factory=dict
    )
    editions: EditionIndex = field(default_factory=EditionIndex)
    names: NamingIndex = field(default_factory=NamingIndex)

    @property
    def has_targets(self) -> bool:
        """Return True when at least one target issue identity is available."""
        return bool(self.cv_id_map or self.exact_number_map or self.number_map)


@dataclass(frozen=True, slots=True)
class _IssueSummaryLoadResult:
    summaries: list[IssueSummary]
    exhaustive: bool


async def load_file_match_target_index(
    session: AsyncSession,
    imp_series: ImportedSeries,
    *,
    duplicate_series: bool,
    metadata_provider: MetadataProvider | None,
    files: list[ImportedFile] | None = None,
    series_file_count: int | None = None,
    filesystem_scan: bool = False,
) -> FileMatchTargetIndex:
    """Load issue identity maps for a matched or duplicate imported series."""
    target_index = FileMatchTargetIndex()

    if imp_series.series_id is not None:
        target_index.existing_series = await session.get(Series, imp_series.series_id)
        issues_result = await session.execute(
            sa_select(Issue, LibraryFile.id)
            .outerjoin(LibraryFile, LibraryFile.issue_id == Issue.id)
            .where(Issue.series_id == imp_series.series_id)
        )
        ambiguous_issue_numbers: set[float] = set()
        for issue, library_file_id in issues_result.all():
            has_library_file = library_file_id is not None
            target_index.issue_entries.append((issue, has_library_file))
            entry: FileMatchTargetEntry = (
                issue.id,
                issue.comicvine_id,
                has_library_file,
                issue,
                issue.title,
            )
            if issue.comicvine_id is not None:
                target_index.cv_id_map[issue.comicvine_id] = entry
            target_index.exact_number_map[issue.effective_issue_number_text] = entry
            if issue.issue_number in ambiguous_issue_numbers:
                continue
            if issue.issue_number in target_index.number_map:
                target_index.number_map.pop(issue.issue_number)
                ambiguous_issue_numbers.add(issue.issue_number)
                continue
            target_index.number_map[issue.issue_number] = entry
        target_index.editions = await load_edition_index(
            session,
            target_index.existing_series,
            (issue for issue, _ in target_index.issue_entries),
        )
        return target_index

    parent_proof = (imp_series.diagnostics or {}).get("embedded_issue_parent")
    if (
        isinstance(parent_proof, dict)
        and parent_proof.get("series_id") == imp_series.cv_id
        and imp_series.cv_match_method == "comicinfo_cv_id"
    ):
        # The archive supplied an issue ID, not a volume ID. Re-read exact cached
        # targets rather than pretending the original tags supplied both IDs.
        return await _cached_embedded_issue_target_index(imp_series, files or [], metadata_provider)

    trusted_source_index = _trusted_source_issue_target_index(imp_series, files or [])
    if trusted_source_index is not None:
        if filesystem_scan and imp_series.cv_match_method in {"folder_cv_id", "comicinfo_cv_id"}:
            missing = _unverified_comicinfo_links(files or [], trusted_source_index)
            if missing:
                cached = await _cached_embedded_issue_target_index(
                    imp_series, missing, metadata_provider
                )
                trusted_source_index.cv_id_map.update(cached.cv_id_map)
                trusted_source_index.cached_issue_metadata.update(cached.cached_issue_metadata)
        return trusted_source_index

    if imp_series.cv_id is not None and metadata_provider is not None:
        try:
            local_issues = None
            if isinstance(metadata_provider, CatalogLookupService) and files:
                ids = _requested_issue_ids(files)
                local_issues = await metadata_provider.get_issue_batch_cached([str(i) for i in ids])
                for issue_id in ids:
                    local_issue = local_issues.get(str(issue_id))
                    if local_issue is None:
                        target_index.unavailable_local_issue_ids[issue_id] = None
                    elif local_issue.series_provider_id != str(imp_series.cv_id):
                        target_index.unavailable_local_issue_ids[issue_id] = (
                            local_issue.series_provider_id
                        )
            load_result = await _load_provider_issue_summaries(
                metadata_provider,
                str(imp_series.cv_id),
                files=files,
                issue_count=imp_series.cv_issue_count,
                target_series_title=imp_series.cv_title or imp_series.raw_series_name,
                local_issues=local_issues,
            )
        except Exception as exc:
            raise ImportProviderDegradedError(
                provider="ComicVine",
                query=imp_series.raw_series_name,
                year=imp_series.raw_year,
                attempts=1,
                last_error=str(exc),
            ) from exc
        if not load_result.summaries and load_result.exhaustive and imp_series.cv_issue_count != 0:
            raise ImportProviderDegradedError(
                provider="ComicVine",
                query=imp_series.raw_series_name,
                year=imp_series.raw_year,
                attempts=1,
                last_error=(
                    "Matched series returned no issue targets from ComicVine "
                    f"(cv_id={imp_series.cv_id})."
                ),
            )
        placeholder = _provider_zero_issue_placeholder_target(
            imp_series,
            files or [],
            series_file_count=series_file_count,
        )
        if not load_result.summaries and load_result.exhaustive and placeholder is not None:
            issue_number, issue_type, issue_title = placeholder
            target_index.number_map[issue_number] = (None, None, False, None, issue_title)
            target_index.synthetic_issue_types[issue_number] = issue_type
            target_index.synthetic_issue_titles[issue_number] = issue_title
        for summary in load_result.summaries:
            provider_id = int(summary.provider_id) if summary.provider_id else None
            entry = (None, provider_id, False, None, summary.title)
            if provider_id is not None:
                target_index.cv_id_map[provider_id] = entry
                if summary.issue_type in {IssueType.HC, IssueType.TPB}:
                    target_index.editions.catalog_formats[provider_id] = summary.issue_type
            exact_text = normalize_issue_number_text(
                summary.issue_number_text or summary.issue_number
            )
            previous = target_index.exact_number_map.get(exact_text)
            if previous is not None and previous[1] != provider_id:
                choices = target_index.editions.catalog.setdefault(exact_text, {})
                choices[previous[1]] = previous[4]
                choices[provider_id] = summary.title
            target_index.exact_number_map[exact_text] = entry
            if exact_text == format_issue_number(summary.issue_number):
                target_index.number_map[summary.issue_number] = entry

    return target_index


def _unverified_comicinfo_links(
    files: list[ImportedFile], index: FileMatchTargetIndex
) -> list[ImportedFile]:
    """Read only missing issue links; never lend a cache hit to a conflicting sibling."""
    links = []
    excluded = set()
    for file in files:
        issue_id = file.comicvine_issue_id
        if issue_id is None or issue_id in index.cv_id_map:
            continue
        signals = (file.diagnostics or {}).get("metadata_signals")
        if (
            isinstance(signals, dict)
            and signals.get("comicvine_issue_id") == "comicinfo"
            and _trusted_issue_series_id(file) is None
            and not _trusted_source_identity_conflicts(file)
        ):
            links.append(file)
        else:
            excluded.add(issue_id)
    return [file for file in links if file.comicvine_issue_id not in excluded]


async def _cached_embedded_issue_target_index(
    imp_series: ImportedSeries,
    files: list[ImportedFile],
    provider: MetadataProvider | None,
) -> FileMatchTargetIndex:
    target_index = FileMatchTargetIndex()
    lookup = explicit_provider_method(provider, "get_issue_batch_cached")
    if lookup is None:
        return target_index
    ids = list(
        dict.fromkeys(
            str(file.comicvine_issue_id) for file in files if _has_trusted_issue_identity(file)
        )
    )
    try:
        metadata = await lookup(ids) if ids else {}
    except (CatalogError, ValueError, TypeError, KeyError):
        return target_index
    for issue_id in ids:
        issue = metadata.get(issue_id)
        if (
            issue is None
            or str(issue.provider_id) != issue_id
            or str(issue.series_provider_id) != str(imp_series.cv_id)
        ):
            continue
        cv_id = int(issue_id)
        target_index.cv_id_map[cv_id] = (None, cv_id, False, None, issue.title)
        target_index.cached_issue_metadata[cv_id] = issue
    return target_index


def _trusted_source_issue_target_index(
    imp_series: ImportedSeries,
    files: list[ImportedFile],
) -> FileMatchTargetIndex | None:
    """Build issue targets from trusted local metadata without provider calls."""
    if imp_series.cv_id is None or not files:
        return None

    target_index = FileMatchTargetIndex()
    has_trusted_source_identity = (
        imp_series.cv_match_method in _TRUSTED_SERIES_MATCH_METHODS
        or any(
            _has_trusted_issue_identity(imp_file)
            and not _trusted_issue_series_mismatch(imp_series, imp_file)
            and _trusted_issue_series_id(imp_file) is not None
            for imp_file in files
        )
    )
    if not has_trusted_source_identity:
        return None

    for imp_file in files:
        source_conflicts = _trusted_source_identity_conflicts(imp_file)
        if source_conflicts:
            _mark_trusted_source_identity_conflict(
                imp_file,
                imp_series,
                conflict_type="trusted_source_identity_conflict",
                identity_conflicts=source_conflicts,
            )
            continue

        target = _trusted_source_issue_target(imp_series, imp_file)
        if target is None:
            if _trusted_issue_series_mismatch(imp_series, imp_file):
                _mark_trusted_source_identity_conflict(
                    imp_file,
                    imp_series,
                    conflict_type="trusted_source_series_id_mismatch",
                )
            else:
                _add_trusted_provisional_target(target_index, imp_file)
            continue
        issue_cv_id, issue_number, issue_title = target
        entry = (None, issue_cv_id, False, None, issue_title)
        target_index.cv_id_map[issue_cv_id] = entry
        if issue_number is not None:
            exact_text = candidate_issue_number_text(imp_file) or format_issue_number(issue_number)
            target_index.exact_number_map[exact_text] = entry
            if exact_text == format_issue_number(issue_number):
                target_index.number_map[issue_number] = entry
                target_index.synthetic_issue_types.pop(issue_number, None)
                target_index.synthetic_issue_titles.pop(issue_number, None)
                target_index.provisional_issue_numbers.discard(issue_number)
            target_index.provisional_exact_types.pop(exact_text, None)

    return target_index


def _add_trusted_provisional_target(
    target_index: FileMatchTargetIndex,
    imp_file: ImportedFile,
) -> None:
    """Add a local issue target when the source knows the series but not the issue ID."""
    if imp_file.comicvine_issue_id is not None:
        return
    issue_number = candidate_issue_number(imp_file)
    if issue_number is None:
        return
    exact_text = candidate_issue_number_text(imp_file) or format_issue_number(issue_number)
    if exact_text in target_index.exact_number_map:
        return
    issue_type = _file_placeholder_issue_type(imp_file) or IssueType.ISSUE
    entry: FileMatchTargetEntry = (None, None, False, None, None)
    target_index.exact_number_map[exact_text] = entry
    target_index.provisional_exact_types[exact_text] = issue_type
    if exact_text == format_issue_number(issue_number):
        target_index.number_map.setdefault(issue_number, entry)
        target_index.synthetic_issue_types[issue_number] = issue_type
        target_index.synthetic_issue_titles[issue_number] = None
        target_index.provisional_issue_numbers.add(issue_number)


def _has_trusted_issue_identity(imp_file: ImportedFile) -> bool:
    diagnostics = imp_file.diagnostics if isinstance(imp_file.diagnostics, dict) else {}
    signals = diagnostics.get("metadata_signals")
    return bool(
        imp_file.comicvine_issue_id is not None
        and isinstance(signals, dict)
        and signals.get("comicvine_issue_id") in _TRUSTED_IDENTITY_SIGNALS
    )


def _trusted_source_issue_target(
    imp_series: ImportedSeries,
    imp_file: ImportedFile,
) -> tuple[int, float | None, str | None] | None:
    """Return a trusted local issue identity when it belongs to the matched series."""
    if imp_file.comicvine_issue_id is None:
        return None
    diagnostics = imp_file.diagnostics if isinstance(imp_file.diagnostics, dict) else {}
    signals = diagnostics.get("metadata_signals")
    if (
        not isinstance(signals, dict)
        or signals.get("comicvine_issue_id") not in _TRUSTED_IDENTITY_SIGNALS
    ):
        return None
    if imp_series.cv_id is None:
        return None
    source_series_cv_id = _safe_int(diagnostics.get("comicvine_series_id"))
    if source_series_cv_id != int(imp_series.cv_id):
        return None

    issue_title = _trusted_source_issue_title(diagnostics)

    return (
        int(imp_file.comicvine_issue_id),
        candidate_issue_number(imp_file),
        issue_title,
    )


def _trusted_source_issue_title(diagnostics: dict[str, object]) -> str | None:
    source_metadata = diagnostics.get("source_metadata")
    if isinstance(source_metadata, dict):
        mylar_issue = source_metadata.get("mylar3_issue")
        if isinstance(mylar_issue, dict):
            raw_title = mylar_issue.get("title")
            if raw_title:
                return str(raw_title)
        comicinfo = source_metadata.get("comicinfo")
        if isinstance(comicinfo, dict):
            raw_title = comicinfo.get("title")
            if raw_title:
                return str(raw_title)
    return None


def _trusted_issue_series_mismatch(
    imp_series: ImportedSeries,
    imp_file: ImportedFile,
) -> bool:
    if not _has_trusted_issue_identity(imp_file) or imp_series.cv_id is None:
        return False
    diagnostics = imp_file.diagnostics if isinstance(imp_file.diagnostics, dict) else {}
    source_series_cv_id = _safe_int(diagnostics.get("comicvine_series_id"))
    return source_series_cv_id is not None and source_series_cv_id != int(imp_series.cv_id)


def _trusted_issue_series_id(imp_file: ImportedFile) -> int | None:
    diagnostics = imp_file.diagnostics if isinstance(imp_file.diagnostics, dict) else {}
    return _safe_int(diagnostics.get("comicvine_series_id"))


def _trusted_source_identity_conflicts(imp_file: ImportedFile) -> list[dict[str, object]]:
    diagnostics = imp_file.diagnostics if isinstance(imp_file.diagnostics, dict) else {}
    source_metadata = diagnostics.get("source_metadata")
    conflicts = (
        source_metadata.get("identity_conflicts") if isinstance(source_metadata, dict) else None
    )
    if not isinstance(conflicts, list):
        return []
    return [dict(conflict) for conflict in conflicts if isinstance(conflict, dict)]


def trusted_source_issue_identity_matches_target(
    imp_series: ImportedSeries,
    imp_file: ImportedFile,
    target_issue_cv_id: int | None,
) -> bool:
    """Return whether trusted local IDs authoritatively identify the target issue."""
    if (
        target_issue_cv_id is None
        or imp_file.comicvine_issue_id != target_issue_cv_id
        or imp_series.cv_id is None
        or not _has_trusted_issue_identity(imp_file)
    ):
        return False
    diagnostics = imp_file.diagnostics if isinstance(imp_file.diagnostics, dict) else {}
    signals = diagnostics.get("metadata_signals")
    if (
        not isinstance(signals, dict)
        or signals.get("comicvine_series_id") not in _TRUSTED_IDENTITY_SIGNALS
    ):
        return False
    if _trusted_issue_series_id(imp_file) != int(imp_series.cv_id):
        return False
    return not _trusted_source_identity_conflicts(imp_file)


def _mark_trusted_source_identity_conflict(
    imp_file: ImportedFile,
    imp_series: ImportedSeries,
    *,
    conflict_type: str,
    identity_conflicts: list[dict[str, object]] | None = None,
) -> None:
    diagnostics = dict(imp_file.diagnostics or {})
    source_series_cv_id = _safe_int(diagnostics.get("comicvine_series_id"))
    diagnostics.update(
        {
            "kind": "metadata_conflict",
            "conflict_type": conflict_type,
            "preserve_series_match": True,
            "rejection_reason": "Trusted local metadata contains conflicting ComicVine IDs.",
            "source_series_cv_id": source_series_cv_id,
            "target_series_cv_id": imp_series.cv_id,
            "source_issue_cv_id": imp_file.comicvine_issue_id,
        }
    )
    if identity_conflicts:
        diagnostics["identity_conflicts"] = identity_conflicts
    imp_file.diagnostics = diagnostics


def _safe_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


async def _load_provider_issue_summaries(
    metadata_provider: MetadataProvider,
    series_provider_id: str,
    *,
    files: list[ImportedFile] | None,
    issue_count: int | None,
    target_series_title: str | None,
    local_issues: dict[str, IssueMetadata] | None = None,
) -> _IssueSummaryLoadResult:
    """Load just enough issue targets to match the incoming files when possible."""
    if not files:
        return _IssueSummaryLoadResult(
            summaries=await metadata_provider.get_issues_for_series(series_provider_id),
            exhaustive=True,
        )

    requested_issue_ids = _requested_issue_ids(files)
    # Never search by number on behalf of a file whose local ID was checked.
    number_files = (
        files if local_issues is None else [f for f in files if f.comicvine_issue_id is None]
    )
    requested_issue_numbers = _requested_issue_numbers(number_files)
    unresolved_file_count = sum(
        1
        for imp_file in files
        if imp_file.comicvine_issue_id is None and candidate_issue_number(imp_file) is None
    )
    summaries: list[IssueSummary] = []

    if requested_issue_ids:
        summaries.extend(
            await _load_issue_summaries_by_issue_ids(
                metadata_provider,
                series_provider_id,
                requested_issue_ids,
                local_issues=local_issues,
            )
        )

    targeted_issue_fetcher = getattr(metadata_provider, "get_issues_for_series_by_numbers", None)
    supports_targeted_issue_fetch = callable(
        getattr(type(metadata_provider), "get_issues_for_series_by_numbers", None)
    )
    if (
        requested_issue_numbers
        and supports_targeted_issue_fetch
        and callable(targeted_issue_fetcher)
    ):
        if _should_full_fetch_single_issue_volume_subtitle(issue_count, files):
            full_summaries = await metadata_provider.get_issues_for_series(series_provider_id)
            return _IssueSummaryLoadResult(
                summaries=_dedupe_issue_summaries([*summaries, *full_summaries]),
                exhaustive=True,
            )
        if _should_full_fetch_single_issue_embedded_number_title(
            issue_count,
            files,
            target_series_title=target_series_title,
        ):
            full_summaries = await metadata_provider.get_issues_for_series(series_provider_id)
            return _IssueSummaryLoadResult(
                summaries=_dedupe_issue_summaries([*summaries, *full_summaries]),
                exhaustive=True,
            )
        if _should_full_fetch_requested_issue_numbers(
            issue_count,
            requested_count=len(requested_issue_numbers),
        ):
            full_summaries = await metadata_provider.get_issues_for_series(series_provider_id)
            return _IssueSummaryLoadResult(
                summaries=_dedupe_issue_summaries([*summaries, *full_summaries]),
                exhaustive=True,
            )
        summaries.extend(await targeted_issue_fetcher(series_provider_id, requested_issue_numbers))
    elif requested_issue_numbers:
        return _IssueSummaryLoadResult(
            summaries=await metadata_provider.get_issues_for_series(series_provider_id),
            exhaustive=True,
        )

    if not requested_issue_ids and not requested_issue_numbers:
        if _should_skip_full_issue_fetch(issue_count):
            return _IssueSummaryLoadResult(summaries=[], exhaustive=False)
        return _IssueSummaryLoadResult(
            summaries=await metadata_provider.get_issues_for_series(series_provider_id),
            exhaustive=True,
        )

    if unresolved_file_count and not _should_skip_full_issue_fetch(issue_count):
        full_summaries = await metadata_provider.get_issues_for_series(series_provider_id)
        return _IssueSummaryLoadResult(
            summaries=_dedupe_issue_summaries([*summaries, *full_summaries]),
            exhaustive=True,
        )

    return _IssueSummaryLoadResult(summaries=_dedupe_issue_summaries(summaries), exhaustive=False)


def _requested_issue_ids(files: list[ImportedFile]) -> list[int]:
    issue_ids = {
        int(imp_file.comicvine_issue_id)
        for imp_file in files
        if imp_file.comicvine_issue_id is not None
    }
    return sorted(issue_ids)


def _requested_issue_numbers(files: list[ImportedFile]) -> list[float | str]:
    return normalize_issue_number_queries(
        candidate_issue_number_text(imp_file) or issue_number
        for imp_file in files
        if (issue_number := candidate_issue_number(imp_file)) is not None
    )


async def _load_issue_summaries_by_issue_ids(
    metadata_provider: MetadataProvider,
    series_provider_id: str,
    issue_ids: list[int],
    *,
    local_issues: dict[str, IssueMetadata] | None = None,
) -> list[IssueSummary]:
    summaries: list[IssueSummary] = []
    for issue_id in issue_ids:
        if local_issues is None:
            issue = await metadata_provider.get_issue(str(issue_id))
        else:
            local_issue = local_issues.get(str(issue_id))
            if local_issue is None:
                continue
            issue = local_issue
        if str(issue.series_provider_id) != str(series_provider_id):
            continue
        summaries.append(
            IssueSummary(
                provider_id=str(issue.provider_id),
                issue_number=issue.issue_number,
                issue_number_text=issue.issue_number_text,
                title=issue.title,
                release_date=issue.release_date,
                cover_url=issue.cover_url,
                issue_type=detect_issue_type(issue.title or ""),
            )
        )
    return summaries


def _should_skip_full_issue_fetch(issue_count: int | None) -> bool:
    return issue_count is not None and issue_count > _FULL_SERIES_FETCH_ISSUE_COUNT_LIMIT


def _should_full_fetch_single_issue_volume_subtitle(
    issue_count: int | None,
    files: list[ImportedFile],
) -> bool:
    """Load issue #1 for one-issue collection volumes split from source volume ordinals."""
    if issue_count != 1:
        return False
    for imp_file in files:
        requested_issue_number = candidate_issue_number(imp_file)
        if requested_issue_number is None or requested_issue_number == 1.0:
            continue
        if volume_subtitle_hint_from_filename(imp_file.file_name or "") is not None:
            return True
    return False


def _should_full_fetch_single_issue_embedded_number_title(
    issue_count: int | None,
    files: list[ImportedFile],
    *,
    target_series_title: str | None,
) -> bool:
    """Load issue #1 when a one-issue provider title embeds the parsed issue number."""
    if issue_count != 1:
        return False
    for imp_file in files:
        issue_number = candidate_issue_number(imp_file)
        if embedded_issue_number_title_match(
            source_series_name=imp_file.parsed_series,
            original_title=imp_file.file_name,
            target_series_title=target_series_title,
            issue_number=issue_number,
        ):
            return True
    return False


def _should_full_fetch_requested_issue_numbers(
    issue_count: int | None,
    *,
    requested_count: int,
) -> bool:
    """Prefer full issue lists when they are no more expensive than targeted calls."""
    if requested_count <= 1 or issue_count is None or _should_skip_full_issue_fetch(issue_count):
        return False
    estimated_full_pages = max(1, math.ceil(max(issue_count, 1) / 100))
    return estimated_full_pages <= requested_count


def _provider_zero_issue_placeholder_target(
    imp_series: ImportedSeries,
    files: list[ImportedFile],
    *,
    series_file_count: int | None = None,
) -> tuple[float, IssueType, str | None] | None:
    """Return a synthetic issue target for exact one-shot/special volumes with no issues."""
    effective_file_count = len(files) if series_file_count is None else series_file_count
    if imp_series.cv_issue_count != 0 or effective_file_count != 1 or len(files) != 1:
        return None
    if not (
        imp_series.cv_match_method == "exact_title_year"
        or (imp_series.cv_match_score is not None and imp_series.cv_match_score >= 0.9)
    ):
        return None

    imp_file = files[0]
    if imp_file.comicvine_issue_id is not None:
        return None

    requested_issue_number = candidate_issue_number(imp_file)
    if requested_issue_number is not None and abs(float(requested_issue_number) - 1.0) >= 0.0001:
        return None

    issue_type = _file_placeholder_issue_type(imp_file) or _series_placeholder_issue_type(
        imp_series
    )
    if issue_type not in _PLACEHOLDER_ISSUE_TYPES:
        return None

    return (
        float(requested_issue_number) if requested_issue_number is not None else 1.0,
        issue_type,
        imp_series.cv_title or imp_series.raw_series_name,
    )


def _file_placeholder_issue_type(imp_file: ImportedFile) -> IssueType | None:
    diagnostics = imp_file.diagnostics if isinstance(imp_file.diagnostics, dict) else {}
    raw_issue_type = diagnostics.get("source_issue_type")
    issue_type = _coerce_issue_type(raw_issue_type)
    if issue_type is not None:
        return issue_type

    source_metadata = diagnostics.get("source_metadata")
    filename_parse = (
        source_metadata.get("filename_parse") if isinstance(source_metadata, dict) else None
    )
    raw_issue_type = filename_parse.get("issue_type") if isinstance(filename_parse, dict) else None
    issue_type = _coerce_issue_type(raw_issue_type)
    if issue_type is not None:
        return issue_type

    parsed = parse_release_title(imp_file.file_name or "")
    return parsed.issue_type if parsed is not None else None


def _series_placeholder_issue_type(imp_series: ImportedSeries) -> IssueType | None:
    diagnostics = imp_series.diagnostics if isinstance(imp_series.diagnostics, dict) else {}
    return _coerce_issue_type(diagnostics.get("source_issue_type"))


def _coerce_issue_type(raw_issue_type: object) -> IssueType | None:
    if not raw_issue_type:
        return None
    try:
        return IssueType(str(raw_issue_type))
    except ValueError:
        return None


def _dedupe_issue_summaries(summaries: list[IssueSummary]) -> list[IssueSummary]:
    deduped: dict[tuple[str, float], IssueSummary] = {}
    for summary in summaries:
        key = (str(summary.provider_id), float(summary.issue_number))
        deduped[key] = summary
    return list(deduped.values())
