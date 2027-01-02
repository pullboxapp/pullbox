"""Recovery readiness is a saved-evidence check, never a file inspection or approval."""

from copy import deepcopy
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, LibraryFile
from pullbox.models.import_job import (
    ImportControlRequest,
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportFileHandlingMode,
    ImportJob,
    ImportJobLog,
    ImportSeriesStatus,
)
from pullbox.models.issue import IssueStatus, IssueType
from pullbox.models.library import LibraryRoot
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.services.api_import_review import row_digest
from tests.integration.metadata_identity.test_api_v2_imports import api as api
from tests.integration.metadata_identity.test_api_v2_imports import confirm
from tests.integration.metadata_identity.test_api_v2_imports import sec_db as sec_db
from tests.integration.test_native_orphan_recovery import _follow_up
from tests.ui.test_native_follow_up_series import completed_group
from tests.unit.test_import_deferred_recovery import add_file

pytest_plugins = ["conftest_security"]


def route(j, fid):
    return f"/{j}/follow-up/files/{fid}/readiness"


async def stage(api, j, fid, iid):
    base = f"/{j}/follow-up/files/{fid}"
    body = {"library_issue_id": iid}
    preview = await api(base + "/preview", body)
    return await api(base + "/confirm", confirm(body, preview))


async def snapshot(factory, j, gid, fid):
    async with factory() as db:
        return (
            row_digest(await db.get(ImportJob, j)),
            row_digest(await db.get(ImportedSeries, gid)),
            row_digest(await db.get(ImportedFile, fid)),
            await db.scalar(select(func.count(ImportJobLog.id))),
            await db.scalar(select(func.count(LibraryFile.id))),
        )


@pytest.mark.parametrize("namespace", ["metron", "gcd"])
async def test_ready_from_saved_evidence_only(api, sec_db, tmp_path, namespace):
    async with sec_db() as db:
        values, gid = await completed_group(
            db, tmp_path, namespace, sibling=True, other_catalog=True
        )
        j, fid, sid, iid, comic, _, service = values
    base = f"/{j}/follow-up/series/{gid}"
    choice = {"library_series_id": sid}
    await api(base + "/confirm", confirm(choice, await api(base + "/preview", choice)))
    url = route(j, fid)
    await api(url, key="read", status=409)
    staged = await stage(api, j, fid, iid)
    comic.unlink()
    before = await snapshot(sec_db, j, gid, fid)
    await api(url, key="write", status=403)
    await api(url, {}, status=405)
    await api(url + "?recover=true", key="read", status=422)
    await api(route(j, 999999), key="read", status=404)
    result = await api(url, key="read")
    assert result["job_id"] == j and result["series_id"] == gid and result["file_id"] == fid
    assert result["library_series_id"] == sid and result["library_issue_id"] == iid
    assert result["handling"] == "managed_copy" and result["source_check_required"]
    assert result["ready_for_review"] and not result["blocked_reason"]
    assert result["other_files_to_review"] == 1 and result["message"]
    assert "confirmation" not in str(result) and "token" not in str(result)
    assert result == await api(url)
    assert before == await snapshot(sec_db, j, gid, fid)
    assert (await api(f"/{j}/files/{fid}"))["file"] == staged
    assert not comic.exists() and not service._metadata_service.mock_calls


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("archived", "archived"),
        ("rollback", "job_unavailable"),
        ("busy", "job_unavailable"),
        ("removed", "destination_removed"),
        ("disabled", "destination_unavailable"),
        ("write_policy", "destination_unavailable"),
        ("series", "series_unverified"),
        ("series_link", "series_unverified"),
        ("issue_link", "issue_identity_conflict"),
        ("issue_missing", "issue_missing"),
        ("number", "issue_number_conflict"),
        ("target", "issue_identity_conflict"),
        ("owned", "owned"),
        ("downloading", "downloading"),
        ("competing", "competing_file"),
        ("source", "source_changed"),
        ("no_signature", "source_evidence_missing"),
        ("safety", "safety_review"),
        ("source_hold", "source_recheck"),
        ("binding", "edition_binding_conflict"),
        ("conflict", "file_conflict"),
        ("assignment", "issue_identity_conflict"),
    ],
)
async def test_actionable_blockers_do_not_change_the_match(api, sec_db, tmp_path, change, reason):
    async with sec_db() as db:
        service, job, group, file, _, issue, comic = await _follow_up(
            db, tmp_path, IdentityNamespace.GCD
        )
        group.status = ImportSeriesStatus.IMPORTED
        group.cv_match_method = "gcd_id"
        await db.commit()
        j, gid, fid, iid = job.id, group.id, file.id, issue.id
        original = comic.read_bytes()
    await stage(api, j, fid, iid)
    url = route(j, fid)
    assert (await api(url))["ready_for_review"]
    async with sec_db.begin() as db:
        job = await db.get(ImportJob, j)
        group = await db.get(ImportedSeries, gid)
        file = await db.get(ImportedFile, fid)
        issue = await db.get(Issue, iid)
        root = await db.get(LibraryRoot, job.target_library_root_id)
        details = deepcopy(file.diagnostics)
        if change == "archived":
            job.archived_at = datetime.now(UTC)
        elif change == "rollback":
            job.progress_snapshot = {"mode": "rollback"}
        elif change == "busy":
            job.control_request = ImportControlRequest.CANCEL
        elif change == "removed":
            job.target_library_root_id = None
            job.removed_library_root_snapshot = {"path": "/secret-data"}
        elif change == "disabled":
            root.enabled = False
        elif change == "write_policy":
            root.allow_managed_writes = False
        elif change == "series":
            group.series_id = None
        elif change == "series_link":
            (
                await db.scalar(select(SeriesExternalIdentity))
            ).verification_state = IdentityVerificationState.STALE
        elif change == "issue_link":
            (
                await db.scalar(select(IssueExternalIdentity))
            ).verification_state = IdentityVerificationState.STALE
        elif change == "issue_missing":
            file.matched_issue_id = None
        elif change == "number":
            issue.issue_number = 12
        elif change == "target":
            file.matched_issue_cv_id = 44212
        elif change in ("owned", "downloading"):
            issue.status = IssueStatus(change)
        elif change == "competing":
            other = await add_file(db, job, group, file_path=str(tmp_path / "other.cbz"))
            other.matched_issue_id = iid
        elif change == "source":
            file.source_signature = {"size": 189}
        elif change == "no_signature":
            file.source_signature = {}
        elif change == "safety":
            details["safety_review"] = {"path": "/secret-data"}
        elif change == "source_hold":
            details["source_revalidation"] = {"code": "source_identity_changed"}
        elif change == "binding":
            details["source_metadata"]["publication_evidence"] = {
                "filename": {"binding": "hardcover"}
            }
            issue.issue_type = IssueType.TPB
        elif change == "conflict":
            file.conflict_group_id = 10
        elif change == "assignment":
            details["manual_file_assignment"]["target_issue_id"] = iid + 1
        file.diagnostics = details
    before = await snapshot(sec_db, j, gid, fid)
    result = await api(url, key="read")
    assert not result["ready_for_review"] and result["blocked_reason"] == reason, result
    assert result["message"] and result["source_check_required"]
    if change == "issue_missing":
        assert result["library_issue_id"] is None
        assert (await api(f"/{j}/files?follow_up_only=true"))["items"][0]["id"] == fid
        assert (await api(f"/{j}"))["follow_up"]
    assert before == await snapshot(sec_db, j, gid, fid)
    assert comic.read_bytes() == original and not service._metadata_service.mock_calls


async def test_in_place_readiness_checks_root_and_limits_review_to_pending_file(
    api, sec_db, tmp_path
):
    async with sec_db() as db:
        _, job, group, file, _, issue, comic = await _follow_up(
            db, tmp_path, IdentityNamespace.METRON
        )
        job.file_handling_mode = ImportFileHandlingMode.IN_PLACE
        job.target_library_root_id = None
        root = await db.scalar(select(LibraryRoot))
        root.allow_referenced_registrations = True
        skipped = await add_file(db, job, group, file_path=str(tmp_path / "skipped.cbz"))
        skipped.status = ImportedFileStatus.SKIPPED
        await db.commit()
        j, fid, iid = job.id, file.id, issue.id
        (tmp_path / "second").mkdir()
        other = await _follow_up(
            db, tmp_path / "second", IdentityNamespace.GCD, identity_base=200, admit=False
        )
        j2 = other[1].id
    await stage(api, j, fid, iid)
    url = route(j, fid)
    await api(route(j2, fid), status=404)
    assert (await api(url))["blocked_reason"] == "destination_unavailable"
    async with sec_db.begin() as db:
        (await db.get(LibraryRoot, root.id)).path = str(comic.parent)
    valid = await api(url)
    assert valid["handling"] == "in_place" and valid["other_files_to_review"] == 0
    assert valid["ready_for_review"]
    async with sec_db.begin() as db:
        file = await db.get(ImportedFile, fid)
        file.diagnostics = {
            k: v for k, v in file.diagnostics.items() if k != "follow_up_issue_choice"
        }
    await api(url, status=409)
