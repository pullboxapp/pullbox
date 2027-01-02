"""A reviewed Follow-up series choice must never recover files or reopen an import."""

from copy import deepcopy
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import LibraryFile, Series
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportJob,
    ImportJobStatus,
    ImportSeriesStatus,
)
from pullbox.models.metadata_identity import SeriesExternalIdentity
from tests.integration.metadata_identity.test_api_v2_imports import api as api
from tests.integration.metadata_identity.test_api_v2_imports import confirm
from tests.integration.metadata_identity.test_api_v2_imports import sec_db as sec_db
from tests.integration.test_native_orphan_recovery import _follow_up
from tests.ui.test_native_follow_up_series import completed_group

pytest_plugins = ["conftest_security"]


def route(job, group):
    return f"/{job}/follow-up/series/{group}"


@pytest.mark.parametrize("namespace", ["metron", "gcd"])
async def test_confirm_only_series_then_read_remaining_choices(api, sec_db, tmp_path, namespace):
    async with sec_db() as db:
        values, gid = await completed_group(db, tmp_path, namespace, sibling=True)
        j, fid, sid, iid, comic, original, service = values
        file = await db.get(ImportedFile, fid)
        evidence = deepcopy(file.diagnostics)
        other = await db.scalar(select(ImportedFile).where(ImportedFile.id != fid))
        other.status = ImportedFileStatus.SKIPPED
        await db.commit()
    url = route(j, gid)
    job = await api(f"/{j}")
    files = await api(f"/{j}/files")
    series = (await api(url + "/candidates", key="read"))["items"][0]
    body = {"library_series_id": sid}
    preview = await api(url + "/preview", body)
    assert preview["job_id"] == j and preview["series"]["id"] == gid
    assert preview["target_series"] == series["target_series"]
    assert preview["target_series"]["provider_ids"][namespace] == "21"
    assert preview["affected_files"] == 1 and not preview.get("target_issue")
    assert await api(f"/{j}") == job and await api(f"/{j}/files") == files
    approval = confirm(body, preview)
    group = await api(url + "/confirm", approval)
    assert group["id"] == gid and group["library_series_id"] == sid
    assert group["status"] == "recovery_pending" and not group["selected"]
    assert group["follow_up"] and group["file_counts"] == {"no_match": 1, "skipped": 1}
    current = await api(f"/{j}")
    assert current["status"] == "completed" and current["follow_up"]
    assert current["progress_revision"] == job["progress_revision"] + 1
    assert await api(f"/{j}/files") == files
    choices = await api(f"/{j}/follow-up/files/{fid}/candidates", key="read")
    assert choices["items"][0]["target_issue"]["id"] == iid
    await api(url + "/confirm", approval, status=409)
    await api(url + "/preview", body, status=409)
    await api(f"/{j}/execute/preview", {}, key="acquire", status=409)
    events = (await api(f"/{j}/events?limit=200"))["items"]
    assert [
        (e["series_id"], e["file_id"])
        for e in events
        if e["event"] == "import_follow_up_series_matched"
    ] == [(gid, None)]
    async with sec_db() as db:
        assert (await db.get(ImportedFile, fid)).diagnostics == evidence
        assert not await db.scalar(select(LibraryFile.id))
    assert original == comic.read_bytes()
    assert not service._metadata_service.mock_calls


async def test_follow_up_confirmation_is_explicit_scoped_and_target_bound(api, sec_db, tmp_path):
    async with sec_db() as db:
        values, gid = await completed_group(db, tmp_path)
        j, fid, sid, *_ = values
        (tmp_path / "another").mkdir()
        other, other_gid = await completed_group(
            db, tmp_path / "another", identity_base=200, admit=False
        )
    url = route(j, gid)
    body = {"library_series_id": sid}
    for key in ("read", "write"):
        await api(url + "/preview", body, key=key, status=403)
    for invalid in (
        {"library_series_id": True},
        {"library_series_id": "1"},
        {**body, "file_id": fid},
        {**body, "selected": True},
        {**body, "execute": True},
    ):
        await api(url + "/preview", invalid, status=422)
    await api(route(j, other_gid) + "/preview", body, status=404)
    await api(url + "/preview", {"library_series_id": 999999}, status=409)
    preview = await api(url + "/preview", body)
    approval = confirm(body, preview)
    for key in ("read", "write", "other"):
        await api(url + "/confirm", approval, key=key, status=409 if key == "other" else 403)
    for invalid in (
        body,
        {**approval, "confirm": False},
        {**approval, "confirm": 1},
        {**approval, "library_issue_id": 1},
    ):
        await api(url + "/confirm", invalid, status=422)
    await api(url + "/confirm", {**approval, "confirmation": "wrong"}, status=409)
    await api(url + "/confirm", {**approval, "library_series_id": other[2]}, status=409)
    await api(route(other[0], other_gid) + "/confirm", approval, status=409)
    review = {"action": "match_series", "series_id": gid, **body}
    await api(f"/{j}/confirm", confirm(review, preview), status=409)
    async with sec_db() as db:
        assert (await db.get(ImportedSeries, gid)).series_id is None
        assert (await db.get(ImportedSeries, other_gid)).series_id is None
    assert (await api(url + "/confirm", approval))["library_series_id"] == sid


@pytest.mark.parametrize(
    "change",
    [
        "archive",
        "rollback",
        "owner",
        "source",
        "sibling",
        "safety",
        "stale",
        "title",
        "removed",
        "selected",
        "job",
        "cv_conflict",
    ],
)
async def test_recheck_all_follow_up_evidence_before_confirm(api, sec_db, tmp_path, change):
    async with sec_db() as db:
        values, gid = await completed_group(db, tmp_path, sibling=True)
        j, fid, sid, _, comic, original, _ = values
    url = route(j, gid)
    body = {"library_series_id": sid}
    approval = confirm(body, await api(url + "/preview", body))
    async with sec_db.begin() as db:
        job = await db.get(ImportJob, j)
        group = await db.get(ImportedSeries, gid)
        other = await db.scalar(select(ImportedFile).where(ImportedFile.id != fid))
        if change == "archive":
            job.archived_at = datetime.now(UTC)
        elif change == "rollback":
            job.progress_snapshot = {"mode": "rollback"}
        elif change == "owner":
            group.series_id = sid
        elif change == "source":
            other.source_signature = {"size": 44}
        elif change == "sibling":
            other.status = ImportedFileStatus.SKIPPED
        elif change == "safety":
            other.diagnostics = {**other.diagnostics, "safety_review": {"path": "/secret-data"}}
        elif change == "stale":
            (
                await db.scalar(select(SeriesExternalIdentity))
            ).verification_state = IdentityVerificationState.STALE
        elif change == "title":
            (await db.get(Series, sid)).title = "Changed"
        elif change == "removed":
            job.target_library_root_id = None
            job.removed_library_root_snapshot = {"path": "/secret-data"}
        elif change == "selected":
            group.selected_for_import = True
        elif change == "job":
            job.status = ImportJobStatus.REVIEW
        elif change == "cv_conflict":
            group.cv_id = 5678
    before = await api(f"/{j}")
    await api(url + "/confirm", approval, status=409)
    assert await api(f"/{j}") == before
    async with sec_db() as db:
        parent = await db.get(ImportedSeries, gid)
        assert parent.series_id == (sid if change == "owner" else None)
        assert parent.status == ImportSeriesStatus.NO_MATCH
        assert "manual_library_series" not in parent.diagnostics
    assert comic.read_bytes() == original


@pytest.mark.parametrize("namespace", [IdentityNamespace.GCD, IdentityNamespace.METRON])
async def test_exact_follow_up_match_never_substitutes_another_verified_owner(
    api, sec_db, tmp_path, namespace
):
    async with sec_db() as db:
        service, job, parent, file, owner, _, comic = await _follow_up(db, tmp_path, namespace)
        parent.series_id = None
        await db.commit()
        j, gid, fid, sid = job.id, parent.id, file.id, owner.id
        (tmp_path / "other").mkdir()
        other, _ = await completed_group(db, tmp_path / "other", identity_base=300, admit=False)
    url = route(j, gid)
    body = {"library_series_id": sid}
    await api(url + "/preview", {"library_series_id": other[2]}, status=409)
    preview = await api(url + "/preview", body)
    comic.unlink()
    result = await api(url + "/confirm", confirm(body, preview))
    assert result["library_series_id"] == sid and not comic.exists()
    assert (await api(f"/{j}/follow-up/files/{fid}/candidates"))["items"][0]["eligible"]
    assert not service._metadata_service.mock_calls
