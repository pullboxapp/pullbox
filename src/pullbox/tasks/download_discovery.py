"""Bind a completed client's files to the requested issue, never to directory order."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import TYPE_CHECKING

from pullbox.core.name_matcher import NameMatcher
from pullbox.core.release_parser import ParsedRelease, parse_release_title
from pullbox.core.release_year_matching import match_release_year
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.services.search_matching import matching_type
from pullbox.services.search_targets import (
    IssueSearchTarget,
    load_issue_search_target,
    missing_issue_filter,
    search_target_statement,
    search_targets_from_rows,
)
from pullbox.tasks import download_post_processing_sources as sources
from pullbox.tasks.download_post_processing_sources import (
    DiscoveryReviewError,
    PostProcessingSourceProbe,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.download import DownloadHistory


def _series_names(target: IssueSearchTarget) -> tuple[str, ...]:
    return (target.series_title, *(target.alternate_names or []))


def _same_series(name: str, target: IssueSearchTarget) -> bool:
    key = NameMatcher.normalize(name)
    return bool(key) and any(key == NameMatcher.normalize(n) for n in _series_names(target))


def _compatible_year(parsed: ParsedRelease, target: IssueSearchTarget) -> bool:
    context = target.matching_year_context
    if parsed.volume_year and context.series_year and parsed.volume_year != context.series_year:
        return False
    if parsed.year and parsed.year == context.series_year:
        return True
    evidence = match_release_year(
        parsed.year,
        wanted_year=target.search_year,
        volume_year=parsed.volume_year,
        context=context,
        issue_type=target.issue_type,
    )
    if target.multiple_series_runs:
        return evidence.matches is True and not evidence.weak
    return evidence.matches is not False


def _coverage(title: str, target: IssueSearchTarget) -> range:
    """Only a single declared, same-series integer range can authorize extra files."""
    parsed = parse_release_title(title, expected_series=_series_names(target))
    if not parsed or not parsed.is_pack or not parsed.pack_range:
        return range(0)
    if not re.fullmatch(r"\d{1,6}-\d{1,6}", parsed.pack_range):
        return range(0)
    start, end = map(int, parsed.pack_range.split("-"))
    name = parsed.series_name or ""
    # Some release names keep the unprefixed range in the parsed series title.
    name = re.sub(r"\s+0*" + str(start) + r"\s*[-\u2013]\s*0*" + str(end) + r"$", "", name)
    if (
        end <= start
        or end - start >= 10000
        or not target.effective_issue_number_text.isdigit()
        or not start <= int(target.effective_issue_number_text) <= end
        or matching_type(target) != IssueType.ISSUE
        or parsed.issue_type != IssueType.ISSUE
        or not _same_series(name, target)
        or not _compatible_year(parsed, target)
    ):
        return range(0)
    return range(start, end + 1)


def _matches(parsed: ParsedRelease, target: IssueSearchTarget) -> bool:
    if parsed.is_pack or not _same_series(parsed.series_name or "", target):
        return False
    if not _compatible_year(parsed, target):
        return False
    kind = matching_type(target)
    if parsed.issue_type != kind and not (
        kind == IssueType.ONE_SHOT and parsed.issue_type == IssueType.ISSUE
    ):
        return False
    number = parsed.issue_number_text
    if number is None:
        return kind != IssueType.ISSUE and target.series_issue_count == 1
    return number.casefold() == target.effective_issue_number_text.casefold()


async def select_members(
    session: AsyncSession, download: DownloadHistory, files: list[Path], *, renamed: bool = False
) -> tuple[tuple[int, Path], ...]:
    target = await load_issue_search_target(session, download.issue_id)
    if target is None:
        raise DiscoveryReviewError("The requested library issue is no longer available.")
    by_number: dict[str, list[tuple[Path, ParsedRelease]]] = {}
    for file in files:
        parsed = parse_release_title(file.name, expected_series=_series_names(target))
        if parsed and not parsed.is_pack:
            by_number.setdefault((parsed.issue_number_text or "").casefold(), []).append(
                (file, parsed)
            )

    def candidates(t: IssueSearchTarget) -> list[Path]:
        numbered = by_number.get(t.effective_issue_number_text.casefold(), [])
        return [p for p, parsed in (*numbered, *by_number.get("", [])) if _matches(parsed, t)]

    requested = candidates(target)
    if len(requested) != 1:
        number = target.effective_issue_number_text
        raise DiscoveryReviewError(
            f"Found {len(requested)} matching files for #{number}. "
            "Review the completed job and keep one matching comic, then retry post-processing."
        )
    primary = ((target.issue_id, requested[0]),)
    if renamed or len(files) == 1 or download.replace_existing_file:
        return primary
    coverage = _coverage(download.title, target)
    if not coverage:
        return primary
    rows = (
        await session.execute(
            search_target_statement()
            .where(
                Issue.series_id == target.series_id,
                Issue.id != target.issue_id,
                Issue.issue_number.between(coverage.start, coverage.stop - 1),
                Issue.status == IssueStatus.WANTED,
                missing_issue_filter(manual=True),
            )
            .order_by(Issue.id)
        )
    ).all()
    selected = list(primary)
    for sibling in await search_targets_from_rows(session, rows):
        number = sibling.effective_issue_number_text
        if (
            not number.isdigit()
            or int(number) not in coverage
            or matching_type(sibling) != IssueType.ISSUE
        ):
            continue
        choices = candidates(sibling)
        if len(choices) != 1:
            return primary
        selected.append((sibling.issue_id, choices[0]))
    if len({p for _, p in selected}) != len(selected):
        return primary
    return tuple(selected)


def _is_release_folder(folder: Path, title: str, extensions: set[str]) -> bool:
    if not title or "/" in title or "\\" in title:
        return False
    release = Path(title)
    name = release.stem if release.suffix.lower() in extensions else title
    return folder.name.casefold() == name.casefold()


async def probe_job(
    session: AsyncSession, download: DownloadHistory, path: Path, extensions: set[str]
) -> PostProcessingSourceProbe:
    """Wait for the exact job first. Never walk an arbitrary parent on a missing path."""
    delays = sources._POST_PROCESSING_SOURCE_RETRY_DELAYS
    sources._reject_filesystem_root_probe(path)
    seen = False
    for attempt, delay in enumerate(delays, 1):
        if delay:
            await asyncio.sleep(delay)
        renamed = False
        root = path
        if not await asyncio.to_thread(path.exists):
            if not (
                attempt == len(delays)
                and download.download_client.is_usenet
                and path.suffix.lower() in extensions
                and _is_release_folder(path.parent, download.title, extensions)
                and await asyncio.to_thread(path.parent.is_dir)
            ):
                continue
            configured_root = await sources._resolve_local_download_root(session, download)
            if (
                not configured_root
                or not path.parent.resolve().is_relative_to(configured_root)
                or path.parent.resolve() == configured_root
            ):
                continue
            root = path.parent
            renamed = True
        seen = True
        files = await asyncio.to_thread(sources.comic_files, root, extensions)
        if not files:
            continue
        if files == [path]:
            return PostProcessingSourceProbe(path, root, True, attempt)
        try:
            selected = await select_members(session, download, files, renamed=renamed)
        except DiscoveryReviewError:
            if attempt < len(delays):
                continue
            raise
        return PostProcessingSourceProbe(selected[0][1], root, True, attempt, selected)
    return PostProcessingSourceProbe(None, path, seen, len(delays))
