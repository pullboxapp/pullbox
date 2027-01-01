"""Review one existing file on disposable databases. No provider or file writes."""

import hashlib
import os
import sys
from pathlib import Path

import pytest
from sqlalchemy import select

from pullbox.core.api_keys import ApiScope
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, LibraryRoot, MatchConfidence
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.services.auth_service import AuthService
from tests.integration.metadata_identity.test_library_matching import _unlinked
from tests.integration.metadata_identity.test_rescan_identity import _catalog, _comic, _owned

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
pytest_plugins = ["conftest_security"]


@pytest.fixture
def sec_db(identity_probe_db):
    return identity_probe_db[1]


@pytest.fixture
async def api(sec_db, sec_user, unauthenticated_client, tmp_path):
    keys = {}
    read, write = ApiScope.READ, ApiScope.LIBRARY
    async with sec_db.begin() as s:
        for name, scopes in (
            ("read", [read]),
            ("write", [write]),
            ("both", [read, write]),
            ("other", [read, write]),
        ):
            raw, _ = await AuthService.generate_api_key(s, sec_user.id, name, scopes=scopes)
            keys[name] = {"X-API-Key": raw}

    async def call(url, body=None, *, key="both", status=200):
        response = await unauthenticated_client.request(
            "GET" if body is None else "POST",
            "/api/v2/library" + url,
            headers=keys[key],
            json=body,
        )
        assert response.status_code == status, (url, response.text[:140])
        for private in (
            str(tmp_path),
            "private-path",
            "hidden-signature",
            "file_path",
            "original_metadata",
            "file_hash",
            "source_signature",
            "<ComicInfo>",
        ):
            assert private not in response.text
        if body and status == 200 and url.endswith("/preview"):
            assert "no-store" in response.headers["cache-control"]
        return response.json()

    return call


async def seed(factory, tmp_path, storage=LibraryFileStorageMode.MANAGED, *, xml=True):
    async with factory() as s:
        root, _, issue, folder = await _catalog(s, tmp_path)
        path = _comic(
            folder,
            "loose.cbz",
            ci="<Number>3</Number>" if xml else "",
            mi='<IDS><ID source="Metron">101</ID></IDS>' if xml else "",
        )
        row = await _unlinked(s, root, issue, path)
        row.storage_mode = storage
        row.file_hash = None
        row.source_signature = {}
        row.page_count = 2
        row.original_metadata = {"ComicInfo.xml": "hidden-signature"}
        row.match_confidence = MatchConfidence.HIGH
        row.parsed_series = "100%_Lights"
        issue.page_count = 32
        await s.commit()
        return row.id, issue.id, root.id, path


async def review(api, fid, iid):
    path = f"/files/{fid}"
    record = await api(path, key="read")
    choice = {"revision": record["revision"], "issue_id": iid}
    preview = await api(path + "/match/preview", choice)
    assert preview["ready"] and preview["confirmation"]
    return {**choice, "confirm": True, "confirmation": preview["confirmation"]}


async def test_inventory_is_local_paged_and_uses_assignments(api, sec_db, tmp_path):
    fid, iid, rid, path = await seed(sec_db, tmp_path)
    async with sec_db.begin() as s:
        root = await s.get(LibraryRoot, rid)
        issue = await s.get(Issue, iid)
        primary = _owned(root, issue, _comic(path.parent, "primary.cbz"))
        primary.match_confidence = MatchConfidence.UNMATCHED
        copy = _owned(root, issue, _comic(path.parent, "copy.cbz"))
        copy.issue_id, copy.copy_issue_id = None, iid
        copy.storage_mode = LibraryFileStorageMode.REFERENCED
        s.add_all([primary, copy])
    path.unlink()  # Inventory is database-only even when a file is offline.
    roots = await api("/roots", key="read")
    assert roots["items"][0]["id"] == rid
    queue = await api("/files?matched=false", key="read")
    (row,) = queue["items"]
    assert row == await api(f"/files/{fid}")
    assert row["id"] == fid and row["assignment"] == "unmatched" and row["revision"]
    assert (await api("/files?q=100%25_"))["total"] == 1
    assert not (await api("/files?q=100xx"))["total"]
    assert not (await api("/files?q=private-path"))["total"]
    assert (await api(f"/files?root_id={rid}&file_format=cbz"))["total"] == 3
    assert (await api("/files?storage_mode=referenced"))["total"] == 1
    owned = await api(f"/files?matched=true&issue_id={iid}&limit=1")
    assert owned["total"] == 2 and owned["has_more"]
    second = await api(f"/files?issue_id={iid}&offset=1")
    pair = [owned["items"][0], second["items"][0]]
    assert {r["assignment"] for r in pair} == {"primary", "copy"}
    assert all(r["issue"]["number"] == "3" and r["revision"] is None for r in pair)
    await api("/files", key="write", status=403)
    await api("/files?limit=201", status=422)
    await api("/files?path=private-path", status=422)
    await api("/files/99999", status=404)
    await api(f"/files/{fid}/match/preview", {"revision": row["revision"]}, status=409)


@pytest.mark.parametrize("storage", list(LibraryFileStorageMode))
async def test_review_suggests_never_assigns_until_confirmed(api, sec_db, tmp_path, storage):
    fid, iid, _, path = await seed(sec_db, tmp_path, storage)
    original = path.read_bytes(), path.stat().st_mtime_ns
    url = f"/files/{fid}/match/"
    file = await api(f"/files/{fid}")
    request = {"revision": file["revision"]}
    for key in ("read", "write"):
        await api(url + "preview", request, key=key, status=403)
    preview = await api(url + "preview", request)
    assert preview["ready"] and preview["file"] == file
    assert preview["issue"]["id"] == iid
    assert preview["issue"]["provider_ids"]["metron"] == "101"
    assert preview["series_provider_ids"]["metron"] == "21"
    assert preview["issue"]["catalog_page_count"] == 32
    assert preview["file"]["page_count"] == 2
    assert preview["evidence"]["comicinfo"]["number"] == "3"
    assert preview["evidence"]["metroninfo"] is not None
    assert preview["evidence"]["claims"] == [
        {"namespace": "metron", "entity_kind": "issue", "external_id": "101"}
    ]
    assert (await api("/files?matched=false"))["total"] == 1
    approval = {**request, "confirmation": preview["confirmation"], "confirm": True}
    await api(url + "confirm", approval, status=422)
    approval["issue_id"] = iid
    for key in ("read", "write"):
        await api(url + "confirm", approval, key=key, status=403)
    await api(url + "confirm", approval, key="other", status=409)
    for bad in (
        {"confirm": False},
        {"confirm": 1},
        {"replace": True},
        {"issue_id": True},
        {"unmatch": True},
    ):
        await api(url + "confirm", {**approval, **bad}, status=422)
    assert (await api(f"/files/{fid}")) == file
    record = await api(url + "confirm", approval)
    assert record["assignment"] == "primary" and record["issue"]["id"] == iid
    assert record["issue"]["status"] == IssueStatus.OWNED.value
    assert record["confidence"] == "manual" and record["revision"] is None
    assert (await api("/files?matched=false"))["total"] == 0
    await api(url + "confirm", approval, status=409)
    assert original == (path.read_bytes(), path.stat().st_mtime_ns)
    async with sec_db() as s:
        row = await s.get(LibraryFile, fid)
        assert row.issue_id == iid and row.storage_mode == storage and row.page_count == 2
        assert row.file_hash == (
            hashlib.sha256(original[0]).hexdigest()
            if storage == LibraryFileStorageMode.MANAGED
            else None
        )
        assert await s.scalar(select(LibraryFile.original_metadata)) == {
            "ComicInfo.xml": "hidden-signature"
        }


async def test_no_guess_requires_explicit_issue_and_exact_target(api, sec_db, tmp_path):
    fid, iid, _, _ = await seed(sec_db, tmp_path, xml=False)
    async with sec_db.begin() as s:
        issue = await s.get(Issue, iid)
        other = Issue(
            series_id=issue.series_id,
            issue_number=4,
            issue_number_text="4",
            status=IssueStatus.WANTED,
        )
        s.add(other)
        await s.flush()
    url = f"/files/{fid}/match/"
    request = {"revision": (await api(f"/files/{fid}"))["revision"]}
    preview = await api(url + "preview", request)
    assert not preview["ready"] and preview["confirmation"] is None and preview["issue"] is None
    approval = await review(api, fid, iid)
    await api(url + "confirm", {**approval, "issue_id": other.id}, status=409)
    assert (await api(url + "confirm", approval))["issue"]["id"] == iid


@pytest.mark.parametrize(
    "change",
    ["file", "provider", "series", "issue", "root", "revision", "owner", "active", "expired"],
)
async def test_review_is_not_permission_to_override_changes(
    api, sec_db, tmp_path, monkeypatch, change
):
    fid, iid, rid, path = await seed(sec_db, tmp_path)
    confirmation = await review(api, fid, iid)
    async with sec_db.begin() as s:
        issue = await s.get(Issue, iid)
        root = await s.get(LibraryRoot, rid)
        if change == "file":
            before = path.stat()
            path.write_bytes(path.read_bytes().replace(b"cover", b"other"))
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        elif change == "provider":
            (await s.scalar(select(IssueExternalIdentity))).external_id = "102"
        elif change == "series":
            (await s.scalar(select(SeriesExternalIdentity))).external_id = "22"
        elif change == "issue":
            issue.title = "New title"
        elif change == "root":
            root.enabled = False
        elif change == "revision":
            (await s.get(LibraryFile, fid)).page_count = 8
        elif change == "owner":
            s.add(_owned(root, issue, _comic(path.parent, "other.cbz")))
        elif change == "active":
            issue.status = IssueStatus.DOWNLOADING
        elif change == "expired":
            monkeypatch.setattr(
                "itsdangerous.TimestampSigner.get_timestamp", lambda self: 9999999999
            )
    before = path.read_bytes()
    reply = await api(f"/files/{fid}/match/confirm", confirmation, status=409)
    assert reply["error"]["code"] == "LIBRARY_MATCH_CHANGED"
    assert (await api(f"/files/{fid}"))["assignment"] == "unmatched"
    assert path.read_bytes() == before


@pytest.mark.parametrize("reason", ["checksum", "provider", "owned", "copy"])
async def test_preview_never_bypasses_ownership_or_identity(api, sec_db, tmp_path, reason):
    fid, iid, rid, path = await seed(sec_db, tmp_path)
    original = path.read_bytes()
    async with sec_db.begin() as s:
        file = await s.get(LibraryFile, fid)
        issue = await s.get(Issue, iid)
        if reason == "checksum":
            file.file_hash = "0" * 64
        elif reason == "provider":
            (await s.scalar(select(IssueExternalIdentity))).external_id = "102"
        elif reason == "owned":
            root = await s.get(LibraryRoot, rid)
            s.add(_owned(root, issue, _comic(path.parent, "existing.cbz")))
        else:
            file.storage_mode = LibraryFileStorageMode.REFERENCED
            file.copy_issue_id = iid
    record = await api(f"/files/{fid}")
    result = await api(
        f"/files/{fid}/match/preview",
        {"issue_id": iid, "revision": record["revision"] or "0" * 64},
        status=409,
    )
    assert result["error"]["code"] == "LIBRARY_MATCH_BLOCKED"
    if reason == "checksum":
        assert "checksum" in result["error"]["message"]
    assert record == await api(f"/files/{fid}")
    assert path.read_bytes() == original
