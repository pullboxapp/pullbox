"""Completed import issue decisions are staged separately from file recovery."""

from copy import deepcopy
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from pullbox.core.exceptions import ValidationError
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportJob,
    ImportJobStatus,
    ImportSeriesStatus,
)
from pullbox.models.issue import IssueStatus
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.services.import_orphans import get_orphaned_series
from tests.integration.metadata_identity.test_api_v2_imports import api as api
from tests.integration.metadata_identity.test_api_v2_imports import confirm
from tests.integration.metadata_identity.test_api_v2_imports import sec_db as sec_db
from tests.integration.test_native_orphan_recovery import _follow_up, _request
from tests.ui.test_native_follow_up_series import completed_group
from tests.unit.test_import_deferred_recovery import add_file

pytest_plugins = ["conftest_security"]


def route(job, file):
    return f"/{job}/follow-up/files/{file}"


@pytest.mark.parametrize("namespace", ["metron", "gcd"])
async def test_follow_up_confirm_one_issue_after_series_choice(api, sec_db, tmp_path, namespace):
    async with sec_db() as db:
        values, gid = await completed_group(
            db, tmp_path, namespace, sibling=True, other_catalog=True
        )
        j, fid, sid, iid, comic, original, service = values
        evidence = deepcopy((await db.get(ImportedFile, fid)).diagnostics["source_metadata"])
        other = await db.scalar(select(ImportedFile.id).where(ImportedFile.id != fid))
    url = route(j, fid)
    body = {"library_issue_id": iid}
    await api(url + "/preview", body, status=409)
    group_url = f"/{j}/follow-up/series/{gid}"
    target = {"library_series_id": sid}
    await api(group_url + "/confirm", confirm(target, await api(group_url + "/preview", target)))
    before = await api(f"/{j}")
    files = await api(f"/{j}/files")
    neighbor = await api(f"/{j}/files/{other}")
    candidate = (await api(url + "/candidates"))["items"][0]
    preview = await api(url + "/preview", body)
    assert preview["file"]["id"] == fid and preview["series"]["id"] == gid
    assert preview["target_issue"] == candidate["target_issue"]
    assert preview["target_series"]["id"] == sid
    assert preview["affected_files"] == 1 and preview["target_editions"]
    assert await api(f"/{j}") == before and await api(f"/{j}/files") == files
    approval = confirm(body, preview)
    result = await api(url + "/confirm", approval)
    assert result["status"] == "matched" and result["matched_issue_id"] == iid
    assert not result["selected"] and result["follow_up"] and not result["actions"]
    assert result["library_file_id"] is None
    outcome = await api(f"/{j}/files/{fid}")
    assert outcome["file"] == result and outcome["registration"] is None
    assert outcome["follow_up_reasons"] == ["recovery_pending"]
    assert await api(f"/{j}/files/{other}") == neighbor
    assert (await api(f"/{j}/files?follow_up_only=true"))["total"] == 2
    updated = await api(f"/{j}")
    assert updated["status"] == "completed" and updated["follow_up"]
    assert updated["progress_revision"] == before["progress_revision"] + 1
    assert updated["file_counts"] == {"matched": 1, "no_match": 1}
    await api(url + "/confirm", approval, status=409)
    await api(url + "/preview", body, status=409)
    await api(route(j, other) + "/preview", body, status=409)
    await api(f"/{j}/execute/preview", {}, key="acquire", status=409)
    events = (await api(f"/{j}/events?limit=200"))["items"]
    assert [
        (e["series_id"], e["file_id"])
        for e in events
        if e["event"] == "import_follow_up_issue_matched"
    ] == [(gid, fid)]
    async with sec_db() as db:
        record = await db.get(ImportedFile, fid)
        assert record.diagnostics["source_metadata"] == evidence
        assert record.diagnostics["reviewed_library_issue"]
        assert not record.include_in_import and not await db.scalar(select(LibraryFile.id))
    assert comic.read_bytes() == original and not service._metadata_service.mock_calls


@pytest.mark.parametrize(
    "status",
    [
        ImportSeriesStatus.IMPORTED,
        ImportSeriesStatus.DUPLICATE,
        ImportSeriesStatus.NO_MATCH,
        ImportSeriesStatus.RECOVERY_PENDING,
    ],
)
async def test_last_match_stays_visible_until_separate_review(api, sec_db, tmp_path, status):
    async with sec_db() as db:
        service, job, parent, file, series, issue, comic = await _follow_up(
            db, tmp_path, IdentityNamespace.GCD
        )
        parent.status = status
        parent.cv_match_method = "gcd_id"
        await db.commit()
        j, gid, fid, iid = job.id, parent.id, file.id, issue.id
        old = await _request(db, job, parent, file, series, issue)
        original = comic.read_bytes()
    url = route(j, fid)
    body = {"library_issue_id": iid}
    preview = await api(url + "/preview", body)
    result = await api(url + "/confirm", confirm(body, preview))
    assert (await api(f"/{j}/files?follow_up_only=true"))["items"] == [result]
    assert (await api(f"/{j}"))["follow_up"]
    assert j in [row["id"] for row in (await api("/follow-up"))["items"]]
    groups = (await api(f"/{j}/series?follow_up_only=true"))["items"]
    assert groups[0]["follow_up"] and groups[0]["status"] == status.value
    assert "dismiss" not in groups[0]["actions"]
    async with sec_db() as db:
        rows, total = await get_orphaned_series(db, job_id=j)
        assert total == 1 and rows[0].id == gid and rows[0].files_no_match == 0
        context = await service.get_orphan_recovery_context(db, gid)
        assert context["native_recovery"] and context["files_remaining"] == 1
        with pytest.raises(ValidationError):
            await service.recover_orphan(db, gid, old, actor_id=42)
        await db.rollback()
        assert not await db.scalar(select(LibraryFile.id))
    assert comic.read_bytes() == original and not service._metadata_service.mock_calls
    # The existing browser recovery path must still work with a fresh decision.
    async with sec_db() as db:
        request = await _request(
            db,
            await db.get(ImportJob, j),
            await db.get(ImportedSeries, gid),
            await db.get(ImportedFile, fid),
            await db.get(Series, series.id),
            await db.get(Issue, iid),
        )
        report = await service.recover_orphan(db, gid, request, actor_id=42)
        await db.commit()
        assert report["imported_count"] == 1
    assert not (await api(f"/{j}/files/{fid}"))["file"]["follow_up"]


async def test_follow_up_issue_approval_is_key_bound_and_file_only(api, sec_db, tmp_path):
    async with sec_db() as db:
        _, job, _, file, _, issue, comic = await _follow_up(db, tmp_path, IdentityNamespace.METRON)
        j, fid, iid = job.id, file.id, issue.id
        (tmp_path / "second").mkdir()
        other = await _follow_up(
            db, tmp_path / "second", IdentityNamespace.GCD, identity_base=200, admit=False
        )
        second, other_file, other_issue = other[1].id, other[3].id, other[5].id
    url = route(j, fid)
    comic.unlink()
    body = {"library_issue_id": iid}
    for key in ("read", "write"):
        await api(url + "/preview", body, key=key, status=403)
    for invalid in (
        {"library_issue_id": True},
        {"library_issue_id": "1"},
        {**body, "selected": True},
        {**body, "recover": True},
        {**body, "library_series_id": 1},
    ):
        await api(url + "/preview", invalid, status=422)
    await api(route(second, fid) + "/preview", body, status=404)
    await api(url + "/preview", {"library_issue_id": other_issue}, status=409)
    await api(url + "/preview", {"library_issue_id": 999999}, status=409)
    preview = await api(url + "/preview", body)
    approval = confirm(body, preview)
    for key in ("read", "write", "other"):
        await api(url + "/confirm", approval, key=key, status=409 if key == "other" else 403)
    for invalid in (
        body,
        {**approval, "confirm": False},
        {**approval, "confirm": 1},
        {**approval, "execute": True},
    ):
        await api(url + "/confirm", invalid, status=422)
    await api(url + "/confirm", {**approval, "confirmation": "wrong"}, status=409)
    await api(
        route(second, other_file) + "/confirm",
        {**approval, "library_issue_id": other_issue},
        status=409,
    )
    await api(f"/{j}/confirm", {**approval, "file_id": fid, "action": "match_file"}, status=409)
    assert (await api(url + "/confirm", approval))["matched_issue_id"] == iid
    assert not comic.exists()


@pytest.mark.parametrize(
    "change",
    [
        "source",
        "held",
        "archived",
        "rollback",
        "job",
        "series",
        "issue",
        "edited",
        "owned",
        "downloading",
        "competing",
        "claimed",
        "series_id",
        "number",
        "safety",
        "revision",
    ],
)
async def test_follow_up_issue_rechecks_evidence_under_lock(api, sec_db, tmp_path, change):
    async with sec_db() as db:
        _, job, parent, file, _, issue, comic = await _follow_up(
            db, tmp_path, IdentityNamespace.METRON
        )
        j, gid, fid, iid = job.id, parent.id, file.id, issue.id
        original = comic.read_bytes()
    url = route(j, fid)
    body = {"library_issue_id": iid}
    approval = confirm(body, await api(url + "/preview", body))
    async with sec_db.begin() as db:
        job = await db.get(ImportJob, j)
        parent = await db.get(ImportedSeries, gid)
        file = await db.get(ImportedFile, fid)
        issue = await db.get(Issue, iid)
        if change == "source":
            file.source_signature = {"size": 35}
        elif change == "held":
            file.diagnostics = {**file.diagnostics, "source_revalidation": {"path": "/secret-data"}}
        elif change == "archived":
            job.archived_at = datetime.now(UTC)
        elif change == "rollback":
            job.progress_snapshot = {"phase": "rollback"}
        elif change == "job":
            job.status = ImportJobStatus.REVIEW
        elif change == "series":
            (
                await db.scalar(select(SeriesExternalIdentity))
            ).verification_state = IdentityVerificationState.STALE
        elif change == "issue":
            (
                await db.scalar(select(IssueExternalIdentity))
            ).verification_state = IdentityVerificationState.STALE
        elif change == "edited":
            issue.title = "Revised title"
        elif change in ("owned", "downloading"):
            issue.status = IssueStatus(change)
        elif change == "competing":
            other = await add_file(db, job, parent, file_path=str(tmp_path / "another.cbz"))
            other.matched_issue_id = iid
        elif change == "claimed":
            file.include_in_import = True
        elif change == "series_id":
            parent.series_id = None
        elif change == "number":
            issue.issue_number = 12
        elif change == "safety":
            file.diagnostics = {**file.diagnostics, "safety_review": {"path": "/secret-data"}}
        elif change == "revision":
            job.progress_revision += 1
    before = await api(f"/{j}")
    await api(url + "/confirm", approval, status=409)
    assert await api(f"/{j}") == before
    async with sec_db() as db:
        current = await db.get(ImportedFile, fid)
        assert current.status == ImportedFileStatus.NO_MATCH and current.matched_issue_id is None
        assert not await db.scalar(select(LibraryFile.id))
    assert original == comic.read_bytes()


async def test_ordinary_unselected_match_is_not_pending_recovery(api, sec_db, tmp_path):
    async with sec_db() as db:
        _, job, parent, file, _, issue, _ = await _follow_up(db, tmp_path, IdentityNamespace.GCD)
        parent.status = ImportSeriesStatus.DUPLICATE
        parent.cv_match_method = "gcd_id"
        file.status = ImportedFileStatus.MATCHED
        file.matched_issue_id = issue.id
        file.include_in_import = False
        await db.commit()
        j, fid = job.id, file.id
    assert not (await api(f"/{j}"))["follow_up"]
    assert (await api(f"/{j}/series?follow_up_only=true"))["total"] == 0
    assert (await api(f"/{j}/files?follow_up_only=true"))["total"] == 0
    assert not (await api(f"/{j}/files/{fid}"))["follow_up_reasons"]
    async with sec_db() as db:
        assert await get_orphaned_series(db, job_id=j) == ([], 0)
