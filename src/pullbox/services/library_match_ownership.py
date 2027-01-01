"""Inspect unassigned comics before serializing the short ownership change."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from pullbox.core.archive import ArchiveError
from pullbox.core.archive_format import archive_format
from pullbox.core.exceptions import ConfigurationError, ValidationError
from pullbox.core.file_safety import (
    FileSafetyError,
    classify_resource_safety_exception,
    get_archive_size_limit_bytes,
    run_safety_checks,
)
from pullbox.core.library_file_ownership import build_file_identity_signature
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.issue_variant import LibraryFileVariant
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, LibraryRoot, MatchConfidence
from pullbox.services.download_identity import FileIdentityError
from pullbox.services.issue_acquisition import acquiring, registered_file
from pullbox.services.issue_file_service import mark_file_removed
from pullbox.services.library_match_identity import MatchEvidence, read_evidence, verify_target
from pullbox.services.library_mutation_coordination import (
    lock_file_mutation_admission,
    require_no_archive_publication,
)
from pullbox.services.rescan_checksums import current_digest
from pullbox.services.rescan_ownership import content_proof, governing_root, policy
from pullbox.utilities.import_guards import active_import_file_mutation_job_id

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

STALE = "The file or its registration changed. Reload the matching queue and review it again."
UNAVAILABLE = "The comic is missing or unreadable. Check the library folder and rescan."


@dataclass(frozen=True)
class InspectedFile:
    evidence: MatchEvidence
    registration: tuple[object, ...]
    signature: dict[str, int | str]
    digest: str


type ReviewGuard = Callable[[LibraryFile, Issue, InspectedFile], Awaitable[None]]


def _registration(file: LibraryFile) -> tuple[object, ...]:
    return (
        file.file_path,
        file.file_name,
        file.library_root_id,
        file.storage_mode,
        file.file_size,
        file.file_format,
        file.file_modified_at,
        file.file_hash,
        file.source_signature,
        file.created_at,
        file.updated_at,
    )


def match_revision(file: LibraryFile) -> str:
    """Bind a queue selection to the displayed registration without exposing its path."""
    data = json.dumps((file.id, _registration(file)), sort_keys=True, default=str)
    return hashlib.sha256(data.encode()).hexdigest()


def _check_unassigned(file: LibraryFile) -> None:
    if file.copy_issue_id is not None:
        raise ValidationError("Unlink this additional digital copy from Issue Details first.")
    if file.issue_id is not None:
        raise ValidationError("This file is already matched. Reload the matching queue.")


async def _roots(session: AsyncSession) -> list[dict[str, Any]]:
    roots = await session.scalars(select(LibraryRoot).execution_options(populate_existing=True))
    return [policy(root) for root in roots]


def _check_path(file: LibraryFile, roots: list[dict[str, Any]]) -> dict[str, int | str]:
    path = Path(file.file_path)
    try:
        root = governing_root(path, roots)
        managed = file.storage_mode == LibraryFileStorageMode.MANAGED
        if (
            root["id"] != file.library_root_id
            or not root["manage" if managed else "reference"]
            or path.name != file.file_name
            or path.resolve(strict=True) != path
            or any((path.parent / name).is_symlink() for name in ("series.json", "cvinfo"))
        ):
            raise ValidationError("Check the file location, links and library root permissions.")
        signature = build_file_identity_signature(path)
        if signature["size"] != file.file_size:
            raise ValidationError(STALE)
        return signature
    except (ConfigurationError, OSError, RuntimeError, ValueError) as exc:
        raise ValidationError(UNAVAILABLE) from exc


def _inspect(
    file: LibraryFile, roots: list[dict[str, Any]], expected: str | None, limit: int
) -> InspectedFile:
    path = Path(file.file_path)
    signature = _check_path(file, roots)
    try:
        if (
            not expected
            and datetime.fromtimestamp(path.stat().st_mtime, UTC) != file.file_modified_at
        ):
            raise ValidationError(STALE)
        if archive_format(path) != file.file_format.value:
            raise ValidationError("The archive format changed. Review the file through Import.")
        inspection = run_safety_checks(path, block_dangerous=True, max_archive_size=limit)
        evidence = read_evidence(path, inspection, limit)
        digest = str(content_proof(path, signature)["content_digest"])
        if expected and digest != expected:
            raise ValidationError(
                "The registered checksum differs. Check the file before matching."
            )
        return InspectedFile(evidence, _registration(file), signature, digest)
    except (ConfigurationError, OSError) as exc:
        raise ValidationError(UNAVAILABLE) from exc
    except FileIdentityError as exc:
        raise ValidationError(exc.reason) from exc
    except (ArchiveError, FileSafetyError, ValueError) as exc:
        block = classify_resource_safety_exception(exc)
        if block and block.kind == "archive_decompressed_size":
            raise ValidationError(
                "The expanded archive exceeds the size limit. Review this file through Import."
            ) from exc
        raise ValidationError(
            "Cannot verify this archive safely. Review the file through Import."
        ) from exc


async def inspect_file(
    session: AsyncSession, file: LibraryFile, *, revision: str | None = None
) -> InspectedFile:
    _check_unassigned(file)
    await session.flush()
    await session.refresh(file, ["updated_at"])
    if revision is not None and match_revision(file) != revision:
        raise ValidationError(STALE)
    return await asyncio.to_thread(
        _inspect,
        file,
        await _roots(session),
        await current_digest(session, file),
        await get_archive_size_limit_bytes(session),
    )


async def assignment_statuses(session: AsyncSession, issues: list[Issue]) -> dict[int, IssueStatus]:
    """Use the same active-work and primary-file checks in the picker and at commit."""

    result = {issue.id: issue.status for issue in issues}
    for ids in batched(result, 400):
        for iid, owned, active in await session.execute(
            select(Issue.id, registered_file(), acquiring()).where(Issue.id.in_(ids))
        ):
            if owned:
                result[iid] = IssueStatus.OWNED
            elif active and result[iid] != IssueStatus.OWNED:
                result[iid] = IssueStatus.DOWNLOADING
    return result


async def check_selection(
    session: AsyncSession,
    current: LibraryFile,
    selected: Issue,
    inspected: InspectedFile,
    *,
    manual: bool,
) -> None:
    """Read-only preview; claim_file repeats these checks under the admission lock."""
    status = (await assignment_statuses(session, [selected]))[selected.id]
    if status == IssueStatus.OWNED:
        raise ValidationError(
            "This issue is already owned. Check the existing file on Issue Details."
        )
    if status == IssueStatus.DOWNLOADING:
        raise ValidationError("Wait for the active download or post-processing job to finish.")
    if await active_import_file_mutation_job_id(session) is not None:
        raise ValidationError("Wait for the active import to finish, then try again.")
    await require_no_archive_publication(
        session, inspected.evidence.path, include_descendants=False
    )
    await verify_target(
        session,
        inspected.evidence,
        selected,
        manual=manual,
        verified_file=current
        if await current_digest(session, current) == inspected.digest
        else None,
    )


async def claim_file(
    session: AsyncSession,
    file: LibraryFile,
    issue: Issue,
    inspected: InspectedFile,
    confidence: MatchConfidence,
    *,
    review_guard: ReviewGuard | None = None,
) -> None:
    """A second request must observe the first request's link, even with a warm identity map."""
    sid = issue.series_id
    await lock_file_mutation_admission(session)
    selected = await session.get(Issue, issue.id, populate_existing=True, with_for_update=True)
    current = await session.get(LibraryFile, file.id, populate_existing=True, with_for_update=True)
    if (
        current is None
        or selected is None
        or selected.series_id != sid
        or _registration(current) != inspected.registration
    ):
        raise ValidationError(STALE)
    _check_unassigned(current)
    await check_selection(
        session, current, selected, inspected, manual=confidence == MatchConfidence.MANUAL
    )
    # Validate a reviewed decision against the locked rows, before changing ownership.
    if review_guard is not None:
        await review_guard(current, selected, inspected)
    if await asyncio.to_thread(_check_path, current, await _roots(session)) != inspected.signature:
        raise ValidationError(STALE)
    current.issue_id = selected.id
    current.match_confidence = confidence
    if current.storage_mode == LibraryFileStorageMode.MANAGED:
        current.file_hash = inspected.digest
    selected.status = IssueStatus.OWNED


async def release_file(session: AsyncSession, file: LibraryFile) -> None:
    """Release the last primary without detaching a cover decision or an additional copy."""
    iid = file.issue_id
    if iid is None:
        return
    await lock_file_mutation_admission(session)
    issue = await session.get(
        Issue,
        iid,
        populate_existing=True,
        with_for_update=True,
        options=[selectinload(Issue.series)],
    )
    current = await session.get(LibraryFile, file.id, populate_existing=True, with_for_update=True)
    if not issue or not current or current.issue_id != iid:
        raise ValidationError(STALE)
    await require_no_archive_publication(
        session, Path(current.file_path), include_descendants=False
    )
    if await session.scalar(
        select(LibraryFileVariant.id).where(LibraryFileVariant.library_file_id == file.id)
    ) or await session.scalar(
        select(LibraryFile.id).where(LibraryFile.copy_issue_id == iid).limit(1)
    ):
        raise ValidationError(
            "Review the digital cover and additional copies on Issue Details first."
        )
    if issue.status == IssueStatus.OWNED and not await session.scalar(
        select(LibraryFile.id)
        .where(LibraryFile.issue_id == iid, LibraryFile.id != file.id)
        .limit(1)
    ):
        mark_file_removed(issue)
