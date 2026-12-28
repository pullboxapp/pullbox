"""Build the same Database Check plan for preview, queue execution and resume."""

import asyncio
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from pullbox.core.exceptions import ConfigurationError, ValidationError
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile, LibraryRoot
from pullbox.models.series import Series
from pullbox.services import db_check_continuity as continuity
from pullbox.services import db_check_service
from pullbox.services.db_check_files import Scope, apply_moves, plan_moves, proof, scan_scope
from pullbox.services.db_check_missing import (
    file_details,
    ownership,
    removal_options,
    remove_missing,
)
from pullbox.services.file_variants import placement
from pullbox.services.library_mutation_coordination import require_no_archive_publication
from pullbox.services.rescan_ownership import missing
from pullbox.services.series_rescan import inspect_rescan_file
from pullbox.services.series_rescan_registration import apply_rescan_match
from pullbox.utilities.db_check_details import apply_details, preview_details
from pullbox.utilities.db_check_relationships import relationships
from pullbox.utilities.db_check_roots import repair_root, root_evidence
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
    proofs = await continuity.bindings(db, (info["issue_id"] for _, info in candidates.values()))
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
                        continuity=continuity.stamp(proofs, [item["issue_id"]]),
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


def key(action: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(action.get(k) for k in ("operation", "record_type", "record_id", "file_path"))


async def execution_plan(db: AsyncSession, config: dict[str, Any]) -> dict[str, Any]:
    """Recreate the preview on dispatch/resume. Never accept identities from job JSON."""
    registrations: dict[str, dict[str, Any]] = {}
    selected = config.get("library_root") or ""
    try:
        scope = await scan_scope(db, selected)
        # File detail actions are verified individually when applied, not by
        # reading the entire library again on every dispatch or resume.
        checks = [c for c in config["checks"] if c not in {"reindex", "relationships"}]
        rows = await plan(db, checks, selected, registrations)
    except (ValidationError, OSError):
        return {}
    approved = {}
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
    return dict(
        approved=approved,
        refresh="reindex" in config["checks"],
        registrations=registrations,
        scope=scope,
    )


async def apply_checked(
    db: AsyncSession, item: dict[str, Any], context: dict[str, Any], receipt: dict[str, Any]
) -> str | None:
    changed = "The file, root or proposed action changed. Run Database Check preview again."
    expected = context.get("approved", {}).get(key(item))
    refresh = item.get("operation") == "reindex" and context.get("refresh")
    if not refresh and (expected is None or expected != item.get("context")):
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
        if refresh:
            async with db.begin_nested():
                return await apply_details(db, scope, item, receipt)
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

            async def verify_registration() -> None:
                await require_no_archive_publication(db, path, include_descendants=False)
                if await scan_scope(db, str(scope.folder)) != scope or not scope.safe(path):
                    raise ValidationError(changed)
                await continuity.require_current(db, [expected["issue_id"]], expected["continuity"])

            async with db.begin_nested():
                outcome, reason = await apply_rescan_match(
                    db, expected["series_id"], match, verify_registration=verify_registration
                )
                if outcome == "review":
                    raise ValidationError(reason)
                if outcome != "added":
                    raise ValidationError(changed)
                file = (
                    await db.scalars(select(LibraryFile).where(LibraryFile.file_path == str(path)))
                ).one()
                receipt.update(
                    path=str(path),
                    details=file_details(file),
                    original=continuity.fingerprint(
                        await db.scalar(
                            select(LibraryFile.original_metadata).where(LibraryFile.id == file.id)
                        )
                    ),
                    file_id=file.id,
                    digest=expected["digest"],
                    placement=placement(file),
                    owner=ownership(issue),
                )
                await continuity.remember(db, receipt, [issue.id])
            return None
        if expected.get("repair_kind") == "verified_move":
            # A late placement failure becomes a warning, not a partially saved move.
            async with db.begin_nested():
                if await apply_moves(db, scope, item["record_id"], expected):
                    receipt.update(series_id=item["record_id"], move=expected)
                    await continuity.remember(db, receipt, [m["issue"] for m in expected["files"]])
                    return None
            return changed
        if expected.get("repair_kind") in {"library_file_root_id", "series_root_id"}:
            async with db.begin_nested():
                await repair_root(db, scope, item)
            receipt.clear()
            return None
    except (OSError, ValidationError, ConfigurationError):
        return changed
    return changed


async def plan(
    db: AsyncSession, checks: list[str], selected: str, registrations: dict[str, dict[str, Any]]
) -> list[DBCheckPreviewFinding]:
    findings = await relationships(db) if "relationships" in checks else []
    if not set(checks).intersection({"orphans", "stale", "referential", "reindex"}):
        return findings
    if not selected:
        available = (
            await db.scalars(select(LibraryRoot.path).where(LibraryRoot.enabled.is_(True)))
        ).all()
        if len(available) != 1:
            raise ValidationError("Select one library root before checking files.")
        selected = available[0]
    scope = await scan_scope(db, selected)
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
                root_proof = await root_evidence(db, scope, item.record_id, item.context)
                if root_proof:
                    item.context.update(root_proof)
                    item.description += " Run root repairs separately. They cannot be rolled back."
                else:
                    item.description += " Verify ownership, root permissions and checksum first."
                    item.suggested_action = "skip"
                    item.allowed_actions = ["skip"]
            findings.append(item)
    if "reindex" in checks:
        findings.extend(await preview_details(db, scope, files))
    return findings
