"""Read-only discovery must agree with reviewed matches, without granting approval."""

from copy import deepcopy
from datetime import UTC, datetime

import pytest
from sqlalchemy import event, select

from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.import_job import ImportedFile, ImportedSeries, ImportJob, ImportJobStatus
from pullbox.models.issue import IssueStatus, IssueType
from pullbox.models.library import FileFormat, LibraryFileStorageMode
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from tests.integration.metadata_identity.test_api_v2_import_matches import decide, stage
from tests.integration.metadata_identity.test_api_v2_imports import api as api
from tests.integration.metadata_identity.test_api_v2_imports import sec_db as sec_db

pytest_plugins = ["conftest_security"]


def paths(job, group, file):
    return (
        f"/{job}/series/{group['series_id']}/candidates",
        f"/{job}/files/{file['file_id']}/candidates",
    )


@pytest.mark.parametrize("namespace", ["metron", "gcd"])
async def test_candidates_are_local_and_read_only(api, sec_db, tmp_path, namespace):
    j, group, choice, comic, _, provider = await stage(
        sec_db, tmp_path, namespace=namespace, other_catalog=True
    )
    groups, files = paths(j, group, choice)
    comic.unlink()  # Discovery must rely on saved evidence, not the archive.
    await api(groups, key="write", status=403)
    await api(files, key="read", status=409)
    before = await api(f"/{j}")
    page = await api(groups + "?q=hARbOr", key="read")
    assert page["total"] == 1
    row = page["items"][0]
    assert row["eligible"] and row["blocked_reason"] is None
    assert row["target_series"]["id"] == group["library_series_id"]
    assert row["target_series"]["provider_ids"][namespace] == "21"
    assert "confirmation" not in str(page)
    assert (await api(f"/{j}")) == before
    await api(f"/{j}/preview", group, key="read", status=403)
    assert (await decide(api, j, group))["target_series"] == row["target_series"]
    await api(groups, status=409)
    before = await api(f"/{j}/files")
    page = await api(files + "?q=13a", key="read")
    assert page["total"] == 1
    row = page["items"][0]
    assert row["eligible"] and not row["blocked_reason"] and not row["message"]
    assert row["target_issue"]["id"] == choice["library_issue_id"]
    assert row["target_editions"] and "confirmation" not in str(page)
    assert (await api(f"/{j}/files")) == before
    assert not before["items"][0]["selected"]
    review = await api(f"/{j}/preview", choice)
    assert review["target_issue"] == row["target_issue"]
    assert review["target_editions"] == row["target_editions"]
    assert not comic.exists() and not provider.mock_calls


async def test_groups_filter_verified_links_and_preserve_conflicting_ids(api, sec_db, tmp_path):
    j, group, choice, *_ = await stage(sec_db, tmp_path)
    groups, _ = paths(j, group, choice)
    async with sec_db.begin() as db:
        (await db.get(ImportedSeries, group["series_id"])).cv_id = 123
        for n, state in enumerate(["verified", "stale"]):
            series = Series(title=f"AAA_{n}", sort_title="AAA", comicvine_id=123 + n)
            db.add(series)
            await db.flush()
            db.add(
                SeriesExternalIdentity(
                    series_id=series.id,
                    identity_namespace=IdentityNamespace.GCD,
                    external_id=str(500 + n),
                    verification_state=IdentityVerificationState(state),
                    evidence_kind=IdentityEvidenceKind.PROVIDER_RESULT,
                )
            )
    page = await api(groups + "?limit=1")
    assert page["total"] == 2 and page["has_more"] and page["items"][0]["eligible"]
    row = (await api(groups + "?offset=1"))["items"][0]
    assert row["blocked_reason"] == "series_identity_conflict" and not row["eligible"]
    assert (await api(groups + "?q=%25"))["total"] == 0
    assert (await api(groups + "?q=AAA_"))["total"] == 1
    await api(f"/{j}/preview", group, status=409)
    await api(groups + "?limit=201", status=422)
    await api(groups + "?select=true", status=422)


@pytest.mark.parametrize(
    "reason",
    [
        "owned",
        "additional_copy",
        "downloading",
        "competing_file",
        "issue_number_conflict",
        "issue_identity_conflict",
        "edition_binding_conflict",
    ],
)
async def test_blocked_reasons_agree_with_preview(api, sec_db, tmp_path, reason):
    xml = (
        "<ComicInfo><Number>13b</Number></ComicInfo>" if reason == "issue_number_conflict" else None
    )
    j, group, choice, comic, raw, provider = await stage(sec_db, tmp_path, sibling=True, xml=xml)
    _, files = paths(j, group, choice)
    await decide(api, j, group)
    async with sec_db.begin() as db:
        file = await db.get(ImportedFile, choice["file_id"])
        issue = await db.get(Issue, choice["library_issue_id"])
        if reason == "owned":
            issue.status = IssueStatus.OWNED
        elif reason == "additional_copy":
            db.add(
                LibraryFile(
                    copy_issue_id=issue.id,
                    library_root_id=(await db.get(ImportJob, j)).target_library_root_id,
                    storage_mode=LibraryFileStorageMode.REFERENCED,
                    file_name="other.cbz",
                    file_path="/secret-data/other.cbz",
                    file_size=5,
                    file_format=FileFormat.CBZ,
                    file_modified_at=datetime.now(UTC),
                )
            )
        elif reason == "downloading":
            issue.status = IssueStatus.DOWNLOADING
        elif reason == "competing_file":
            sibling = await db.scalar(select(ImportedFile).where(ImportedFile.id != file.id))
            sibling.matched_issue_id = issue.id
        elif reason == "issue_identity_conflict":
            file.comicvine_issue_id = 888
        elif reason == "edition_binding_conflict":
            details = deepcopy(file.diagnostics)
            details["source_metadata"]["publication_evidence"] = {
                "filename": {"binding": "hardcover"}
            }
            file.diagnostics = details
            issue.issue_type = IssueType.TPB
    row = (await api(files, key="read"))["items"][0]
    assert not row["eligible"] and row["message"]
    assert row["blocked_reason"] == ("owned" if reason == "additional_copy" else reason)
    await api(f"/{j}/preview", choice, status=409)
    assert comic.read_bytes() == raw and not provider.mock_calls


async def test_scope_and_review_state_are_checked_at_read_time(api, sec_db, tmp_path):
    j, group, choice, *_ = await stage(sec_db, tmp_path)
    groups, files = paths(j, group, choice)
    (tmp_path / "second").mkdir()
    other, *_ = await stage(sec_db, tmp_path / "second", identity_base=200, admit=False)
    for url in paths(other, group, choice):
        await api(url, status=404)
    await decide(api, j, group)
    async with sec_db.begin() as db:
        link = await db.scalar(
            select(SeriesExternalIdentity).where(
                SeriesExternalIdentity.series_id == group["library_series_id"]
            )
        )
        link.verification_state = IdentityVerificationState.STALE
    await api(files, status=409)
    async with sec_db.begin() as db:
        (await db.get(ImportJob, j)).status = ImportJobStatus.COMPLETED
    for url in (groups, files):
        await api(url, status=409)


async def test_candidate_lookup_respects_member_holds(api, sec_db, tmp_path):
    j, group, choice, *_ = await stage(sec_db, tmp_path, sibling=True)
    groups, _ = paths(j, group, choice)
    async with sec_db.begin() as db:
        sibling = await db.scalar(select(ImportedFile).where(ImportedFile.id != choice["file_id"]))
        sibling.diagnostics = {
            **sibling.diagnostics,
            "safety_exception": {"private": "secret-data"},
        }
    assert "match_series" in (await api(f"/{j}/series"))["items"][0]["actions"]
    assert (await api(groups, status=409))["error"]["code"] == "IMPORT_MATCH_UNAVAILABLE"
    await api(f"/{j}/preview", group, status=409)


async def test_issue_pages_use_batched_evidence_and_only_verified_links(api, sec_db, tmp_path):
    j, group, choice, *_ = await stage(
        sec_db, tmp_path, xml="<ComicInfo><Number>13a</Number></ComicInfo>"
    )
    _, files = paths(j, group, choice)
    await decide(api, j, group)
    async with sec_db.begin() as db:
        engine = db.bind.sync_engine
        for n in range(20, 30):
            issue = Issue(
                series_id=group["library_series_id"],
                issue_number=n,
                issue_number_text=str(n) if n != 20 else None,
                title=f"Test {n}" if n != 20 else "Legacy",
            )
            db.add(issue)
            await db.flush()
            if n != 29:
                db.add(
                    IssueExternalIdentity(
                        issue_id=issue.id,
                        identity_namespace=IdentityNamespace.GCD,
                        external_id=str(500 + n),
                        verification_state=IdentityVerificationState.VERIFIED,
                        evidence_kind=IdentityEvidenceKind.PROVIDER_RESULT,
                    )
                )
    counts = []

    def count(*args):
        counts.append(1)

    event.listen(engine, "before_cursor_execute", count)
    try:
        await api(files + "?limit=1")
        single = len(counts)
        counts.clear()
        page = await api(files + "?limit=10")
        assert len(counts) <= single + 2
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert page["total"] == 10
    assert [row["eligible"] for row in page["items"]] == [True] + [False] * 9
    assert (await api(files + "?q=20"))["items"] == [page["items"][1]]
    assert (await api(files + "?q=test%2028"))["total"] == 1
    assert (await api(files + "?q=test%2029"))["total"] == 0
    assert (await api(files + "?offset=10"))["items"] == []
