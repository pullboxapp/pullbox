"""Import Follow-up is advisory. Completed jobs never acquire Review permissions."""

from copy import deepcopy
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.import_job import (
    ImportControlRequest,
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportJobStatus,
    ImportSeriesStatus,
    ImportSourceType,
)
from pullbox.models.issue import IssueStatus
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.services.import_library_selection import library_series_identity
from tests.integration.metadata_identity.test_api_v2_imports import api as api
from tests.integration.metadata_identity.test_api_v2_imports import sec_db as sec_db
from tests.integration.test_native_orphan_recovery import _follow_up
from tests.ui.test_native_follow_up_series import completed_group

pytest_plugins = ["conftest_security"]


def paths(job, group, file):
    base = f"/{job}/follow-up"
    return f"{base}/series/{group}/candidates", f"{base}/files/{file}/candidates"


@pytest.mark.parametrize("namespace", ["metron", "gcd"])
async def test_completed_untagged_group_then_saved_issue_choices(api, sec_db, tmp_path, namespace):
    async with sec_db() as db:
        values, gid = await completed_group(db, tmp_path, namespace, other_catalog=True)
        j, f, sid, iid, comic, _, service = values
    groups, files = paths(j, gid, f)
    comic.unlink()  # No inspection of the original archive on either read.
    before = await api(f"/{j}")
    assert before["status"] == "completed" and before["follow_up"]
    await api(groups, key="write", status=403)
    await api(groups + "?recovery=true", status=422)
    await api(groups + "?limit=201", status=422)
    await api(groups, {}, status=405)
    page = await api(groups + "?limit=1&q=harbor", key="read")
    assert page["total"] == 1 and not page["has_more"]
    assert page["items"][0]["eligible"]
    assert page["items"][0]["target_series"]["id"] == sid
    assert "confirmation" not in str(page) and "token" not in str(page)
    assert (await api(groups + "?offset=1"))["items"] == []
    assert (await api(groups + "?q=%25"))["total"] == 0
    assert (await api(files, status=409))["error"]["code"] == "IMPORT_SERIES_REQUIRED"
    assert await api(f"/{j}") == before

    # Simulate a separately saved series choice. It does not import the file.
    async with sec_db.begin() as db:
        parent = await db.get(ImportedSeries, gid)
        parent.series_id = sid
        parent.status = ImportSeriesStatus.RECOVERY_PENDING
        identity = await library_series_identity(db, await db.get(Series, sid))
        parent.diagnostics = {**parent.diagnostics, "manual_library_series": identity}
    before = await api(f"/{j}/files/{f}")
    await api(files, key="write", status=403)
    await api(files, {}, status=405)
    result = await api(files + "?q=13a", key="read")
    assert result["total"] == 1
    row = result["items"][0]
    assert row["eligible"] and row["blocked_reason"] is None
    assert row["target_issue"]["id"] == iid and row["target_editions"]
    assert "confirmation" not in str(result) and "token" not in str(result)
    assert (await api(files + "?offset=5"))["items"] == []
    assert (await api(f"/{j}/files/{f}")) == before
    for url in (groups, files):
        await api(url.replace("/follow-up", ""), status=409)
    for action in [
        {"action": "match_series", "series_id": gid, "library_series_id": sid},
        {"action": "match_file", "file_id": f, "library_issue_id": iid},
    ]:
        await api(f"/{j}/preview", action, status=409)
    async with sec_db() as db:
        file = await db.get(ImportedFile, f)
        assert not file.include_in_import and file.matched_issue_id is None
        assert not await db.scalar(select(LibraryFile.id))
    async with sec_db.begin() as db:
        link = await db.scalar(
            select(SeriesExternalIdentity).where(
                SeriesExternalIdentity.identity_namespace == namespace
            )
        )
        link.external_id = "999"
    for url in (groups, files):
        assert (await api(url, status=409))["error"]["code"] == "IMPORT_SERIES_UNVERIFIED"
    assert not service._metadata_service.mock_calls and not comic.exists()


@pytest.mark.parametrize("namespace", [IdentityNamespace.METRON, IdentityNamespace.GCD])
async def test_exact_series_never_falls_back_to_a_title_search(api, sec_db, tmp_path, namespace):
    async with sec_db() as db:
        service, job, parent, file, owner, _, comic = await _follow_up(db, tmp_path, namespace)
        parent.series_id = None
        await db.commit()
        j, gid, fid, sid = job.id, parent.id, file.id, owner.id
        original = comic.read_bytes()
        (tmp_path / "second").mkdir()
        other, other_gid = await completed_group(
            db, tmp_path / "second", identity_base=200, admit=False
        )
    groups, files = paths(j, gid, fid)
    result = await api(groups, key="read")
    assert [r["target_series"]["id"] for r in result["items"] if r["eligible"]] == [sid]
    assert result["total"] == 1
    for path in paths(j, other_gid, other[1]):
        await api(path, status=404)
    await api(files, status=409)
    async with sec_db.begin() as db:
        link = await db.scalar(
            select(SeriesExternalIdentity).where(SeriesExternalIdentity.series_id == sid)
        )
        link.verification_state = IdentityVerificationState.STALE
    assert (await api(groups, status=409))["error"]["code"] == "IMPORT_SERIES_UNVERIFIED"
    for refs, reason in [
        ([{"namespace": namespace.value, "id": "999"}], "IMPORT_SERIES_MISSING"),
        (
            [
                {"namespace": namespace.value, "id": "21"},
                {"namespace": namespace.value, "id": "999"},
            ],
            "IMPORT_SERIES_CONFLICT",
        ),
        ([], "IMPORT_SERIES_CONFLICT"),
    ]:
        async with sec_db.begin() as db:
            parent = await db.get(ImportedSeries, gid)
            parent.diagnostics = {"metron_import": {"identities": refs}, "private": "secret-data"}
        assert (await api(groups, status=409))["error"]["code"] == reason
    assert original == comic.read_bytes() and not service._metadata_service.mock_calls


@pytest.mark.parametrize(
    "status",
    [ImportSeriesStatus.IMPORTED, ImportSeriesStatus.DUPLICATE, ImportSeriesStatus.NO_MATCH],
)
async def test_file_choices_use_current_links_and_preserve_resolved_files(
    api, sec_db, tmp_path, status
):
    from tests.unit.test_import_deferred_recovery import add_file

    async with sec_db() as db:
        service, job, parent, file, _, issue, comic = await _follow_up(
            db, tmp_path, IdentityNamespace.GCD
        )
        parent.status = status
        parent.files_no_match = 0  # Historical counters are not authoritative.
        parent.cv_match_method = "gcd_id"
        neighbor = await add_file(db, job, parent, file_path=str(tmp_path / "resolved.cbz"))
        neighbor.status = ImportedFileStatus.IMPORTED
        await db.commit()
        j, gid, f, iid, other = job.id, parent.id, file.id, issue.id, neighbor.id
        original, evidence = comic.read_bytes(), deepcopy(file.diagnostics)
    groups, files = paths(j, gid, f)
    await api(groups, status=409)
    await api(paths(j, gid, other)[1], status=409)
    row = (await api(files, key="read"))["items"][0]
    assert row["eligible"] and row["target_issue"]["id"] == iid
    for state, reason in [(IssueStatus.OWNED, "owned"), (IssueStatus.DOWNLOADING, "downloading")]:
        async with sec_db.begin() as db:
            (await db.get(Issue, iid)).status = state
        row = (await api(files))["items"][0]
        assert row["blocked_reason"] == reason and row["message"] and not row["eligible"]
    async with sec_db.begin() as db:
        (
            await db.scalar(select(SeriesExternalIdentity))
        ).verification_state = IdentityVerificationState.STALE
    assert (await api(files, status=409))["error"]["code"] == "IMPORT_SERIES_UNVERIFIED"
    async with sec_db() as db:
        assert (await db.get(ImportedFile, f)).diagnostics == evidence
        assert (await db.get(ImportedFile, other)).status == ImportedFileStatus.IMPORTED
    assert comic.read_bytes() == original and not service._metadata_service.mock_calls


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("failed", "IMPORT_FOLLOW_UP_UNAVAILABLE"),
        ("review", "IMPORT_FOLLOW_UP_UNAVAILABLE"),
        ("archived", "IMPORT_FOLLOW_UP_UNAVAILABLE"),
        ("rollback", "IMPORT_FOLLOW_UP_UNAVAILABLE"),
        ("busy", "IMPORT_FOLLOW_UP_UNAVAILABLE"),
        ("rematch", "IMPORT_FOLLOW_UP_UNAVAILABLE"),
        ("prepared", "IMPORT_FOLLOW_UP_UNAVAILABLE"),
        ("mylar", "IMPORT_SOURCE_UNSUPPORTED"),
        ("removed", "IMPORT_DESTINATION_REMOVED"),
        ("source", "IMPORT_SOURCE_RECHECK"),
        ("safety", "IMPORT_SAFETY_REVIEW"),
        ("selected", "IMPORT_SOURCE_HELD"),
    ],
)
async def test_recovery_holds_explain_why_without_leaking_paths(
    api, sec_db, tmp_path, change, code
):
    async with sec_db() as db:
        _, job, parent, file, *_ = await _follow_up(db, tmp_path, IdentityNamespace.METRON)
        if change in ("failed", "review"):
            job.status = ImportJobStatus(change)
        elif change == "archived":
            job.archived_at = datetime.now(UTC)
        elif change == "rollback":
            job.progress_snapshot = {"mode": "rollback"}
        elif change == "busy":
            job.control_request = ImportControlRequest.CANCEL
        elif change == "rematch":
            parent.diagnostics = {**parent.diagnostics, "rematch_pending": True}
        elif change == "prepared":
            job.progress_snapshot = {
                "deferred_recovery": {"state": "prepared", "series_ids": [parent.id]}
            }
        elif change == "mylar":
            job.source_type = ImportSourceType.MYLAR3
        elif change == "removed":
            job.target_library_root_id = None
            job.removed_library_root_snapshot = {"path": "/secret-data"}
        elif change == "source":
            file.diagnostics = {
                **file.diagnostics,
                "source_revalidation": {"code": "source_identity_changed"},
            }
        elif change == "safety":
            file.status = ImportedFileStatus.SAFETY_BLOCKED
        elif change == "selected":
            file.include_in_import = True
        await db.commit()
        urls = paths(job.id, parent.id, file.id)
    for path in urls:
        error = (await api(path, key="read", status=409))["error"]
        assert error["code"] == code and error["message"]
