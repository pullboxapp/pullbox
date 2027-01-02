"""Database-only Import review against disposable saved catalogs and staged archives."""

from copy import deepcopy

import pytest
from sqlalchemy import select

from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportJob,
    ImportJobStatus,
)
from pullbox.models.issue import IssueStatus, IssueType
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from tests.integration.metadata_identity.test_api_v2_imports import api as api
from tests.integration.metadata_identity.test_api_v2_imports import confirm
from tests.integration.metadata_identity.test_api_v2_imports import sec_db as sec_db
from tests.ui.test_import_library_selection import seed_library_choice

pytest_plugins = ["conftest_security"]


async def stage(sec_db, tmp_path, **kwargs):
    async with sec_db() as db:
        j, f, sid, iid, comic, raw, service = await seed_library_choice(db, tmp_path, **kwargs)
        file = await db.get(ImportedFile, f)
        assert file.status == ImportedFileStatus.NO_MATCH
        group = {
            "action": "match_series",
            "series_id": file.import_series_id,
            "library_series_id": sid,
        }
        choice = {"action": "match_file", "file_id": f, "library_issue_id": iid}
        await db.commit()
    provider = service._metadata_service._provider
    provider.reset_mock()
    return j, group, choice, comic, raw, provider


async def decide(api, job_id, request):
    preview = await api(f"/{job_id}/preview", request)
    assert preview["action"] == request["action"]
    await api(f"/{job_id}/confirm", confirm(request, preview))
    return preview


@pytest.mark.parametrize("namespace", ["metron", "gcd"])
async def test_explicit_matches_do_not_select_or_import(api, sec_db, tmp_path, namespace):
    j, group, choice, comic, original, provider = await stage(
        sec_db, tmp_path, namespace=namespace, sibling=True
    )
    gid, fid = group["series_id"], choice["file_id"]
    async with sec_db() as db:
        evidence = deepcopy((await db.get(ImportedFile, fid)).diagnostics["source_metadata"])
    assert "match_series" in (await api(f"/{j}/series"))["items"][0]["actions"]
    await api(f"/{j}/preview", choice, status=409)
    review = await decide(api, j, group)
    assert review["target_series"]["id"] == group["library_series_id"]
    assert review["target_series"]["provider_ids"][namespace] == "21"
    assert review["affected_files"] == 2 and not review["target_issue"]
    await api(f"/{j}/confirm", confirm(group, review), status=409)
    parent = (await api(f"/{j}/series"))["items"][0]
    assert parent["status"] == "duplicate" and not parent["selected"]
    rows = (await api(f"/{j}/files"))["items"]
    assert all("match_file" in f["actions"] and not f["selected"] for f in rows)
    review = await decide(api, j, choice)
    assert review["target_issue"]["id"] == choice["library_issue_id"]
    assert review["target_issue"]["provider_ids"][namespace] == "101"
    assert review["target_issue"]["number"] == "13A" and review["target_editions"]
    assert review["file"]["id"] == fid and review["affected_files"] == 1
    await api(f"/{j}/confirm", confirm(choice, review), status=409)
    rows = (await api(f"/{j}/files"))["items"]
    file = next(f for f in rows if f["id"] == fid)
    neighbor = next(f for f in rows if f["id"] != fid)
    assert file["status"] == "matched" and file["actions"] == ["select_file"]
    assert not file["selected"] and file["matched_issue_id"] == choice["library_issue_id"]
    assert neighbor["status"] == "no_match" and not neighbor["selected"]
    events = (await api(f"/{j}/events?limit=200"))["items"]
    assert [
        (e["event"], e["series_id"], e["file_id"])
        for e in events
        if e["event"].startswith("import_library_")
    ] == [
        ("import_library_series_matched", gid, None),
        ("import_library_issue_matched", gid, fid),
    ]
    await api(f"/{j}/preview", {**choice, "file_id": neighbor["id"]}, status=409)
    await api(f"/{j}/execute/preview", {}, key="acquire", status=409)
    await decide(api, j, {"action": "select_file", "file_id": fid, "selected": True})
    execution = await api(f"/{j}/execute/preview", {}, key="acquire")
    assert execution["file_ids"] == [fid]
    async with sec_db() as db:
        assert (await db.get(ImportJob, j)).status == ImportJobStatus.REVIEW
        assert (await db.get(ImportedSeries, gid)).files_matched == 1
        assert (await db.get(ImportedFile, fid)).diagnostics["source_metadata"] == evidence
        assert await db.scalar(select(LibraryFile)) is None
    assert comic.read_bytes() == original and not list((tmp_path / "library").iterdir())
    assert not provider.mock_calls


async def test_exact_review_requires_same_key_and_current_target(api, sec_db, tmp_path):
    j, group, choice, *_ = await stage(sec_db, tmp_path)
    url = f"/{j}"
    await api(url + "/preview", group, key="read", status=403)
    for request in (
        {"action": "match_series", "series_id": group["series_id"]},
        {**choice, "library_issue_id": True},
        {**choice, "selected": True},
        {**group, "file_id": choice["file_id"]},
        {**group, "library_issue_id": 2},
        {**choice, "repair_source_metadata": True},
        {**group, "action": "dismiss"},
    ):
        await api(url + "/preview", request, status=422)
    preview = await api(url + "/preview", group)
    approval = confirm(group, preview)
    await api(url + "/confirm", approval, key="read", status=403)
    await api(url + "/confirm", approval, key="other", status=409)
    await api(url + "/confirm", {**approval, "confirm": False}, status=422)
    async with sec_db.begin() as db:
        series = await db.get(Series, group["library_series_id"])
        series.title = "Changed after preview"
    await api(url + "/confirm", approval, status=409)
    async with sec_db.begin() as db:
        assert (await db.get(ImportedSeries, group["series_id"])).series_id is None
        (await db.scalar(select(SeriesExternalIdentity))).verification_state = "stale"
    await api(url + "/preview", group, status=409)


@pytest.mark.parametrize(
    "change", ["identity", "number", "owned", "busy", "safety", "completed", "source"]
)
async def test_recheck_file_evidence_before_assignment(api, sec_db, tmp_path, change):
    j, group, choice, comic, raw, _ = await stage(sec_db, tmp_path)
    await decide(api, j, group)
    preview = await api(f"/{j}/preview", choice)
    async with sec_db.begin() as db:
        file = await db.get(ImportedFile, choice["file_id"])
        target = await db.get(Issue, choice["library_issue_id"])
        if change == "identity":
            (await db.scalar(select(IssueExternalIdentity))).verification_state = "stale"
        elif change == "number":
            target.issue_number_text = "13B"
        elif change == "owned":
            target.status = IssueStatus.OWNED
        elif change == "busy":
            parent = await db.get(ImportedSeries, file.import_series_id)
            parent.diagnostics = {**parent.diagnostics, "rematch_pending": True}
        elif change == "safety":
            file.status = ImportedFileStatus.SAFETY_BLOCKED
        elif change == "completed":
            (await db.get(ImportJob, j)).status = ImportJobStatus.COMPLETED
        else:
            file.source_signature = {"changed": True}
    await api(f"/{j}/confirm", confirm(choice, preview), status=409)
    async with sec_db() as db:
        file = await db.get(ImportedFile, choice["file_id"])
        assert not file.matched_issue_id and not file.include_in_import
    assert comic.read_bytes() == raw


async def test_manual_match_does_not_override_xml_number(api, sec_db, tmp_path):
    j, group, choice, *_ = await stage(
        sec_db, tmp_path, xml="<ComicInfo><Number>13b</Number></ComicInfo>"
    )
    await decide(api, j, group)
    await api(f"/{j}/preview", choice, status=409)


async def test_target_must_belong_to_the_reviewed_series(api, sec_db, tmp_path):
    j, group, choice, *_ = await stage(sec_db, tmp_path)
    await decide(api, j, group)
    async with sec_db.begin() as db:
        other = Series(title="Other", sort_title="Other", year_start=2024)
        db.add(other)
        await db.flush()
        (await db.get(Issue, choice["library_issue_id"])).series_id = other.id
    await api(f"/{j}/preview", choice, status=409)


async def test_stale_and_contradictory_edition_are_blocked(api, sec_db, tmp_path):
    j, group, choice, *_ = await stage(sec_db, tmp_path)
    await decide(api, j, group)
    async with sec_db.begin() as db:
        file = await db.get(ImportedFile, choice["file_id"])
        diagnostics = deepcopy(file.diagnostics)
        diagnostics["source_metadata"]["publication_evidence"] = {
            "filename": {"binding": "hardcover"}
        }
        file.diagnostics = diagnostics
        (await db.get(Issue, choice["library_issue_id"])).issue_type = IssueType.HC
    preview = await api(f"/{j}/preview", choice)
    async with sec_db.begin() as db:
        (await db.get(Issue, choice["library_issue_id"])).issue_type = IssueType.TPB
    await api(f"/{j}/confirm", confirm(choice, preview), status=409)
    await api(f"/{j}/preview", choice, status=409)


async def test_stale_group_or_changed_member_cannot_claim_parent(api, sec_db, tmp_path):
    j, group, choice, *_ = await stage(sec_db, tmp_path, sibling=True)
    review = await api(f"/{j}/preview", group)
    async with sec_db.begin() as db:
        sibling = await db.scalar(select(ImportedFile).where(ImportedFile.id != choice["file_id"]))
        sibling.status = ImportedFileStatus.SAFETY_BLOCKED
    await api(f"/{j}/confirm", confirm(group, review), status=409)
    assert "match_series" not in (await api(f"/{j}/series"))["items"][0]["actions"]
    await api(f"/{j}/preview", group, status=409)
