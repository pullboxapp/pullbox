"""Recover only independently identified local comics from a mixed filesystem group."""

from __future__ import annotations

from dataclasses import replace
from itertools import batched
from typing import TYPE_CHECKING, NamedTuple

from sqlalchemy import select

from pullbox.core.issue_numbers import format_issue_number
from pullbox.models.issue import Issue
from pullbox.models.series import Series
from pullbox.services.import_xml_identity_conflict import RECHECK_IDENTITY_MESSAGES

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.collection_scanner import DiscoveredFile, DiscoveredSeries
    from pullbox.models.import_job import ImportedFile


class EmbeddedPair(NamedTuple):
    volume: int
    issue: int
    number: str | None

    def agrees(self, volume: int | None, issue: int | None, number: str) -> bool:
        return self.volume == volume and self.issue == issue and self.number in (None, number)


def _pair(source: dict[str, object]) -> EmbeddedPair | None:
    evidence = source.get("metron_import")
    if (
        not isinstance(evidence, dict)
        or evidence.get("primary_source") not in (None, "comicvine")
        or evidence.get("problems") != []
        or evidence.get("series_sidecar")
        or source.get("identity_conflicts")
        or source.get("file_safety")
    ):
        return None
    ids: dict[str, int] = {}
    for ref in evidence.get("identities", []):
        kind, value = ref["kind"], ref["id"]
        if ref["namespace"] != "comicvine" or kind not in {"series", "issue"} or kind in ids:
            return None
        if not value.isascii() or not value.isdecimal() or len(value) > 10:
            return None
        ids[kind] = int(value)
        if not 0 < ids[kind] < 2**31:
            return None
    if "issue" not in ids or "series" not in ids:
        return None
    return EmbeddedPair(ids["series"], ids["issue"], evidence.get("number"))


async def separate_verified_comicvine_files(
    session: AsyncSession, groups: list[DiscoveredSeries]
) -> list[DiscoveredSeries]:
    candidates: dict[tuple[int, str], EmbeddedPair] = {}
    for index, group in enumerate(groups):
        grouping = group.diagnostics.get("native_folder_grouping")
        if not isinstance(grouping, dict) or not grouping.get("identity_required"):
            continue
        for file in group.files:
            pair = _pair(file.metadata_diagnostics)
            if (
                pair
                and file.comicvine_issue_id in (None, pair.issue)
                and file.comicvine_series_id in (None, pair.volume)
            ):
                candidates[index, file.file_path] = pair
    if not candidates:
        return groups
    verified: dict[EmbeddedPair, str] = {}
    for ids in batched({pair.issue for pair in candidates.values()}, 300):
        rows = await session.execute(
            select(
                Series.comicvine_id,
                Issue.comicvine_id,
                Issue.issue_number_text,
                Issue.issue_number,
                Series.title,
            )
            .join_from(Issue, Series, Series.id == Issue.series_id)
            .where(Issue.comicvine_id.in_(ids))
        )
        for volume, issue_id, exact, numeric, title in rows:
            if volume is None or issue_id is None:
                continue
            verified[EmbeddedPair(volume, issue_id, exact or format_issue_number(numeric))] = title
            verified[EmbeddedPair(volume, issue_id, None)] = title

    if not verified:
        return groups
    result = []
    for index, group in enumerate(groups):
        buckets: dict[int | None, list[DiscoveredFile]] = {}
        for file in group.files:
            pair = candidates.get((index, file.file_path))
            volume = None
            if pair and pair in verified:
                volume = pair.volume
                file = replace(
                    file,
                    comicvine_issue_id=pair.issue,
                    metadata_diagnostics={
                        **file.metadata_diagnostics,
                        "mixed_folder_verified_comicvine": True,
                    },
                )
            buckets.setdefault(volume, []).append(file)
        if not any(key is not None for key in buckets):
            result.append(group)
            continue
        for cv_id, files in buckets.items():
            cohort = replace(
                group,
                files=files,
                file_count=len(files),
                sample_paths=[f.file_path for f in files[:5]],
            )
            if cv_id is not None:
                grouping = group.diagnostics["native_folder_grouping"]
                assert isinstance(grouping, dict)
                cohort = replace(
                    cohort,
                    folder_cv_id=None,
                    comicinfo_cv_id=cv_id,
                    raw_series_name=verified[candidates[index, files[0].file_path]],
                    diagnostics={
                        **group.diagnostics,
                        "native_folder_grouping": {**grouping, "identity_required": False},
                    },
                )
            result.append(cohort)
    return result


def mixed_comicvine_target_conflict(
    file: ImportedFile, series: Series | None, issue: Issue | None
) -> dict[str, str | bool] | None:
    source = (file.diagnostics or {}).get("source_metadata")
    if not isinstance(source, dict) or not source.get("mixed_folder_verified_comicvine"):
        return None
    pair = _pair(source)
    if (
        pair
        and series
        and issue
        and series.id == issue.series_id
        and pair.agrees(series.comicvine_id, issue.comicvine_id, issue.effective_issue_number_text)
    ):
        return None
    reason = "mixed_folder_comicvine_target_changed"
    return {
        "kind": "metadata_conflict",
        "conflict_type": reason,
        "preserve_series_match": True,
        "rejection_reason": RECHECK_IDENTITY_MESSAGES[reason],
    }
