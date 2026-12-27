"""Build the same Database Check plan for preview, queue execution and resume."""

import asyncio
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from pullbox.core.exceptions import ConfigurationError, ValidationError
from pullbox.core.file_safety import (
    FileSafetyError,
    get_archive_size_limit_bytes,
    run_safety_checks,
)
from pullbox.core.library_file_ownership import build_file_identity_signature
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile, LibraryRoot
from pullbox.models.series import Series
from pullbox.services import db_check_service
from pullbox.services.db_check_files import Scope, apply_moves, plan_moves, proof, scan_scope
from pullbox.services.db_check_missing import (
    DETAIL_FIELDS,
    file_details,
    ownership,
    removal_options,
    remove_missing,
)
from pullbox.services.file_variants import follow_verified_placement, placement
from pullbox.services.rescan_checksums import digest_evidence
from pullbox.services.rescan_ownership import missing
from pullbox.services.series_rescan import inspect_rescan_file
from pullbox.services.series_rescan_registration import apply_rescan_match
from pullbox.utilities.executors.series_rescan import SeriesRescanExecutor
from pullbox.utilities.import_guards import active_import_file_mutation_job_id
from pullbox.utilities.schemas import DBCheckPreviewFinding


def _finding(
    key: str,
    check: str,
    kind: str,
    path: str,
    description: str,
    *,
    record: int | None = None,
    action: str = "skip",
    **context: Any,
) -> DBCheckPreviewFinding:
    return DBCheckPreviewFinding(
        finding_id=key,
        check_type=check,
        record_type=kind,
        record_id=record,
        file_path=path,
        description=description,
        suggested_action=action,
        allowed_actions=["skip"] if action == "skip" else [action, "skip"],
        context=context,
    )


async def _untracked(
    db: AsyncSession,
    scope: Scope,
    paths: list[Path],
    series: list[Series],
    files: list[LibraryFile],
    registrations: dict[str, dict[str, Any]],
) -> list[DBCheckPreviewFinding]:
    folders: dict[str, list[int]] = defaultdict(list)
    for entry in series:
        if entry.path:
            folders[entry.path].append(entry.id)
    occupied = {f.issue_id for f in files}
    inspections: dict[int, dict[str, Any]] = {}
    candidates: dict[Path, tuple[int, dict[str, Any]]] = {}
    counts: Counter[int] = Counter()
    for path in paths:
        matches = folders.get(str(path.parent), [])
        if len(matches) != 1 or path.parent == scope.folder:
            continue
        sid = matches[0]
        if sid not in inspections:
            inspections[sid] = await SeriesRescanExecutor().build_job_context(
                db, {"series_id": sid}
            )
        item = await asyncio.to_thread(inspect_rescan_file, path, inspections[sid])
        if candidate := item.get("candidate_issue_id"):
            counts[candidate] += 1
        if (
            item["outcome"] == "register"
            and item.get("verified_issue")
            and not item.get("moved_from")
            and item.get("issue_id") not in occupied
        ):
            candidates[path] = (sid, item)
    findings = []
    for n, path in enumerate(paths, 1):
        key = f"stale-{n}"
        candidate = candidates.get(path)
        if candidate and counts[candidate[1]["issue_id"]] == 1:
            sid, item = candidate
            sha = item.get("managed_digest")
            if not sha:
                signature = await asyncio.to_thread(proof, path)
                if signature:
                    sha = signature["content_digest"]
            if sha:
                registrations[str(path)] = item
                findings.append(
                    _finding(
                        key,
                        "stale",
                        "file",
                        str(path),
                        "Verified the provider issue ID and edition. Register this file in place.",
                        action="add",
                        series_id=sid,
                        issue_id=item["issue_id"],
                        digest=sha,
                        root_id=scope.root["id"],
                        managed="managed_digest" in item,
                    )
                )
                continue
        findings.append(
            _finding(
                key,
                "stale",
                "file",
                str(path),
                "Cannot verify a unique, unowned issue. Review this file in Import.",
                import_review=True,
            )
        )
    return findings


async def _reindex(
    db: AsyncSession, scope: Scope, item: dict[str, Any], limit: int, receipt: dict[str, Any]
) -> str | None:
    file = await db.get(LibraryFile, item["record_id"], populate_existing=True)
    if not file or file.file_path != item["file_path"] or file.library_root_id != scope.root["id"]:
        return "File registration changed. Run preview again."
    path = Path(file.file_path)
    if not scope.safe(path) or not path.is_file():
        return "File is unavailable. Check its mount or path."
    digest = item["context"]["digest"]
    if not digest:
        return "No verified checksum. Review the file in Reconcile metadata or Import."
    signature = await asyncio.to_thread(proof, path)
    if not signature or signature["content_digest"] != digest:
        return "Checksum mismatch. Review the file in Integrity Check. Saved details were kept."
    try:
        await asyncio.to_thread(
            run_safety_checks, path, block_dangerous=True, max_archive_size=limit
        )
        refreshed = LibraryFile(file_path=file.file_path)
        ok = await db_check_service.refresh_library_file_metadata(refreshed, enabled_roots=[])
        if not ok or not refreshed.page_count:
            return "Cannot verify archive pages. Run Integrity Check."
        if any(signature.get(k) != v for k, v in build_file_identity_signature(path).items()):
            return "File changed during inspection. Run preview again."
    except (ConfigurationError, FileSafetyError, ValueError, OSError):
        return "Archive could not be safely inspected. Run Integrity Check or Rescan."
    previous = placement(file)
    receipt.update(details=file_details(file), path=file.file_path, digest=digest, file_id=file.id)
    for key in DETAIL_FIELDS:
        setattr(file, key, getattr(refreshed, key))
    await follow_verified_placement(db, file, previous)
    receipt.update(after=file_details(file), placement=placement(file))
    return None


def key(action: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(action.get(k) for k in ("operation", "record_type", "record_id", "file_path"))


async def execution_plan(db: AsyncSession, config: dict[str, Any]) -> dict[str, Any]:
    """Recreate the preview on dispatch/resume. Never accept identities from job JSON."""
    registrations: dict[str, dict[str, Any]] = {}
    selected = config.get("library_root") or ""
    try:
        scope = await scan_scope(db, selected)
        rows = await plan(db, config["checks"], selected, registrations)
    except (ValidationError, OSError):
        return {}
    approved = {}
    reindex = []
    for row in rows:
        if row.suggested_action == "skip" and "remove" not in row.allowed_actions:
            continue
        action = dict(
            operation="remove" if "remove" in row.allowed_actions else row.suggested_action,
            record_type=row.record_type,
            record_id=row.record_id,
            file_path=row.file_path,
            context=row.context,
        )
        approved[key(action)] = row.context
        if row.suggested_action == "reindex":
            files = [
                f
                for f in await db.scalars(
                    select(LibraryFile)
                    .where(LibraryFile.library_root_id == scope.root["id"])
                    .order_by(LibraryFile.id)
                )
                if scope.safe(Path(f.file_path))
            ]
            digests, _ = await digest_evidence(db, files)
            for file in files:
                record: dict[str, Any] = dict(
                    operation="reindex",
                    record_type="library_file",
                    record_id=file.id,
                    file_path=file.file_path,
                    context=dict(digest=digests[file.id], root_id=scope.root["id"]),
                )
                approved[key(record)] = record["context"]
                reindex.append(record)
    return dict(
        approved=approved,
        reindex=reindex,
        registrations=registrations,
        scope=scope,
        limit=await get_archive_size_limit_bytes(db),
    )


async def apply_checked(
    db: AsyncSession, item: dict[str, Any], context: dict[str, Any], receipt: dict[str, Any]
) -> str | None:
    changed = "The file, root or proposed action changed. Run Database Check preview again."
    expected = context.get("approved", {}).get(key(item))
    if expected is None or expected != item.get("context"):
        return changed
    try:
        scope = await scan_scope(db, str(context["scope"].folder))
        if scope != context["scope"] or await active_import_file_mutation_job_id(db) is not None:
            return changed
        receipt.update(
            db_check=1, kind=item["operation"], root=scope.root, folder=str(scope.folder)
        )
        if item["operation"] == "remove":
            async with db.begin_nested():
                await remove_missing(db, scope, item, receipt)
            return None
        if item["operation"] == "reindex":
            if item["record_type"] != "library_file":
                return changed
            return await _reindex(db, scope, item, context["limit"], receipt)
        if item["operation"] == "add":
            path = Path(item["file_path"])
            if not scope.safe(path):
                return changed
            match = context["registrations"][str(path)]
            if not expected["managed"]:
                evidence = await asyncio.to_thread(proof, path)
                if not evidence or evidence["content_digest"] != expected["digest"]:
                    return changed
            issue = await db.scalar(
                select(Issue)
                .options(joinedload(Issue.series))
                .where(Issue.id == expected["issue_id"])
            )
            if not issue:
                return changed
            receipt["status"] = issue.status
            async with db.begin_nested():
                outcome, reason = await apply_rescan_match(db, expected["series_id"], match)
                if outcome == "review":
                    return reason
                if outcome != "added":
                    raise ValidationError(changed)
                file = (
                    await db.scalars(select(LibraryFile).where(LibraryFile.file_path == str(path)))
                ).one()
                receipt.update(
                    path=str(path),
                    file_id=file.id,
                    digest=expected["digest"],
                    placement=placement(file),
                    owner=ownership(issue),
                )
            return None
        if expected.get("repair_kind") == "verified_move":
            # A late placement failure becomes a warning, not a partially saved move.
            async with db.begin_nested():
                if await apply_moves(db, scope, item["record_id"], expected):
                    receipt.update(series_id=item["record_id"], move=expected)
                    return None
            return changed
        if expected.get("repair_kind") in {"library_file_root_id", "series_root_id"}:
            await db_check_service.apply_db_check_repair(db, item)
            receipt.clear()
            return None
    except (OSError, ValidationError, ConfigurationError):
        return changed
    return changed


async def plan(
    db: AsyncSession, checks: list[str], selected: str, registrations: dict[str, dict[str, Any]]
) -> list[DBCheckPreviewFinding]:
    if not set(checks).intersection({"orphans", "stale", "referential", "reindex"}):
        return []
    if not selected:
        available = (
            await db.scalars(select(LibraryRoot.path).where(LibraryRoot.enabled.is_(True)))
        ).all()
        if len(available) != 1:
            raise ValidationError("Select one library root before checking files.")
        selected = available[0]
    scope = await scan_scope(db, selected)
    findings = []
    files = list(await db.scalars(select(LibraryFile).order_by(LibraryFile.id)))
    series = list(await db.scalars(select(Series)))
    moves = {}
    possible_moves: set[int] = set()
    absent = (
        [f for f in files if scope.safe(Path(f.file_path)) and missing(Path(f.file_path))]
        if "orphans" in checks
        else []
    )
    # Even an orphans-only check must not release ownership of a renamed file.
    if "stale" in checks or absent:
        paths = await asyncio.to_thread(scope.discover, {f.file_path for f in files})
        detected = await plan_moves(db, scope, files, paths, series, possible_moves)
    if "stale" in checks:
        moves = detected
        for sid, move in moves.items():
            items = move["files"]
            new = items[0]["new"] if len(items) == 1 else move["target_path"]
            findings.append(
                _finding(
                    f"move-{sid}",
                    "stale",
                    "series",
                    new,
                    f"Verified by checksum. Repair moved file paths ({len(items)}) "
                    "without replacing library records.",
                    record=sid,
                    action="repair",
                    **move,
                )
            )
        relocated = {item["new"] for m in moves.values() for item in m["files"]}
        findings.extend(
            await _untracked(
                db,
                scope,
                [p for p in paths if str(p) not in relocated],
                series,
                files,
                registrations,
            )
        )
    if "orphans" in checks:
        repaired = {item["id"] for m in moves.values() for item in m["files"]}
        options = await removal_options(db, scope, files, absent, possible_moves)
        for f in absent:
            if f.id in repaired:
                continue
            evidence = options.get(f.id, {})
            message = "Check the folder, checksum and other copies. Registration retained."
            if f.id in possible_moves:
                message = "Possible move. Check untracked files before removing this record."
            if evidence:
                status = evidence["next_status"].title()
                message = (
                    f"Missing file. Remove record sets #{evidence['number']} to {status}. "
                    "No files will be deleted."
                )
            finding = _finding(
                f"orphans-{f.id}",
                "orphans",
                "library_file",
                f.file_path,
                message,
                record=f.id,
                **evidence,
            )
            if evidence:
                finding.allowed_actions.append("remove")
            findings.append(finding)
    if "referential" in checks:
        for raw in await db_check_service.build_referential_findings(db):
            item = DBCheckPreviewFinding(**raw)
            if item.file_path and not scope.safe(Path(item.file_path)):
                continue
            if item.context.get("repair_kind") == "series_path":
                if item.record_id in moves:
                    continue
                # A folder name or provider suffix is not proof of a move.
                item.description = (
                    "Stored series path differs. Check untracked files "
                    "to verify a move by checksum."
                )
                item.suggested_action = "skip"
            if (
                item.suggested_action == "delete"
                or not item.file_path
                or not Path(item.file_path).exists()
            ):
                item.suggested_action = "skip"
            if item.suggested_action == "skip":
                item.allowed_actions = ["skip"]
            elif item.context.get("repair_kind") in {"library_file_root_id", "series_root_id"}:
                item.description += " Run root repairs separately. They cannot be rolled back."
            findings.append(item)
    if "reindex" in checks:
        findings.append(
            _finding(
                "reindex-1",
                "reindex",
                "library",
                str(scope.folder),
                "Refresh file details only for comics with verified checksums.",
                action="reindex",
                repair_kind="reindex_root",
                target_root_path=str(scope.folder),
                root_id=scope.root["id"],
            )
        )
    return findings
