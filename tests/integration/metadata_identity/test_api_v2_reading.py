"""Private API v2 reader contracts, exercised on two disposable users and archives."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi import Request
from sqlalchemy import select

from pullbox.api.v1 import reader
from pullbox.config import get_settings
from pullbox.core.api_keys import ApiScope
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.reader import IssueReaderState, SeriesReaderBookmark, StoryArcReaderBookmark
from pullbox.models.story_arc import IssueStoryArc
from pullbox.models.user import User
from pullbox.schemas.reader import ReaderManifestResponse, ReaderProgressUpdate
from pullbox.services.auth_service import AuthService
from pullbox.services.reader_content_service import ReaderContentService
from tests.integration.metadata_identity.test_api_v2_foundation import issue_key
from tests.integration.metadata_identity.test_api_v2_foundation import sec_db as sec_db
from tests.integration.metadata_identity.test_reader_qualification import _library
from tests.integration.test_reader_file_continuity import _write_cbz

pytest_plugins = ["conftest_security"]
ROOT = "/api/v2"
SCOPES = ["reading:read", "reading:write"]


async def test_reading_grants_are_explicit(authenticated_client, unauthenticated_client):
    client = unauthenticated_client
    old, _ = await issue_key(authenticated_client, ["read", "library:write", "admin"])
    assert (await client.get(ROOT + "/reading", headers=old)).status_code == 403
    for scopes, write in [(["reading:read"], False), (SCOPES, True)]:
        key, _ = await issue_key(authenticated_client, scopes)
        ops = (await client.get(ROOT + "/capabilities", headers=key)).json()["operations"]
        assert "GET /api/v2/reading" in ops
        assert ("PUT /api/v2/reader/issues/{issue_id}/progress" in ops) == write
        assert "GET /api/v2/library/stats" not in ops
        assert not any("pages/" in op or "/download" in op or "/cache" in op for op in ops)
    assert (await authenticated_client.get(ROOT + "/reading")).status_code == 401


@pytest.fixture
async def library(unauthenticated_client, sec_app, sec_db, tmp_path):
    sec_app.state.reader_content_service = ReaderContentService(cache_dir=tmp_path / "cache")
    users, entries = await _library(sec_db, tmp_path, count=3)
    keys = {}
    async with sec_db.begin() as db:
        for name, user, scopes in (
            ("one", users[0], SCOPES),
            ("two", users[1], SCOPES),
            ("read", users[0], SCOPES[:1]),
            ("write", users[0], SCOPES[1:]),
        ):
            token, _ = await AuthService.generate_api_key(
                db, user.id, name, scopes=[ApiScope(s) for s in scopes]
            )
            keys[name] = {"X-API-Key": token}
        sid = (await db.get(Issue, entries[0].issue_id)).series_id

    async def call(path, body=None, *, key="one", status=200):
        response = await unauthenticated_client.request(
            "GET" if body is None else "PUT", ROOT + path, json=body, headers=keys[key]
        )
        expected = (status,) if isinstance(status, int) else status
        assert response.status_code in expected, (path, response.status_code, response.text[:250])
        if response.status_code == 200:
            assert "no-store" in response.headers["cache-control"]
        for hidden in (
            "file_path",
            "file_hash",
            "content_revision",
            "user_id",
            "/api/v1/",
            str(tmp_path),
        ):
            assert hidden not in response.text
        return response.json() if isinstance(status, int) else response.status_code

    return call, entries, sid


def issue(entry):
    return f"/reader/issues/{entry.issue_id}"


def series(sid):
    return f"/reader/series/{sid}/bookmark"


def arc(entry):
    return f"/reader/story-arcs/{entry.story_arc_id}/bookmark"


async def position(call, entry, sid, *, in_arc=False):
    manifest = await call(issue(entry) + "/manifest")
    assert manifest["page_count"] == 5 and manifest["number"].endswith("A")
    assert manifest["reading_arcs"][0]["entry_id"] == entry.id
    bookmark = await call(arc(entry) if in_arc else series(sid))
    target = (
        {"story_arc_id": entry.story_arc_id, "entry_id": entry.id} if in_arc else {"series_id": sid}
    )
    return {
        "expected_version": manifest["state"]["state_version"],
        "revision": manifest["revision"],
        "page_count": 5,
        "page_index": 1,
        "bookmark": {**target, "expected_revision": bookmark["revision"]},
    }


async def test_reads_are_private_side_effect_free_and_gated(library, sec_db, monkeypatch):
    call, (first, _, _), sid = library
    url = issue(first)
    assert (await call(url + "/state", key="read"))["state"]["state_version"] == 0
    await call("/reading", key="write", status=403)
    await call("/reading?user_id=1", status=422)
    await call("/reading?limit=101", status=422)
    await call("/reading?view=all", status=422)
    await call(url + "/pages/0", status=404)
    body = await position(call, first, sid)
    await call(arc(first))
    await call(url + "/progress", body, key="read", status=403)
    await call(url + "/progress", body, key="write", status=403)
    await call(url + "/progress", {**body, "user_id": 1}, status=422)
    async with sec_db() as db:
        for model in (IssueReaderState, SeriesReaderBookmark, StoryArcReaderBookmark):
            assert await db.scalar(select(model.id)) is None
    disabled = get_settings().model_copy(update={"reader_enabled": False})
    monkeypatch.setattr("pullbox.api.v2.reading.get_settings", lambda: disabled)
    for path in ("/reading", url + "/state", url + "/manifest", series(sid), arc(first)):
        await call(path, status=404)
    await call(url + "/progress", body, status=404)


async def test_lists_completion_and_want_to_read_use_one_version(library, sec_db):
    call, entries, _ = library
    first = entries[0]
    for entry in entries:
        result = await call(
            issue(entry) + "/want-to-read", {"want_to_read": True, "expected_version": 0}
        )
        assert result["changed"] and result["state"]["state_version"] == 1
    page = await call("/reading?view=want-to-read&offset=1&limit=2", key="read")
    assert page["total"] == 3 and not page["has_more"]
    assert [i["number"] for i in page["items"]] == ["2A", "1A"]
    assert not (await call("/reading?view=want-to-read", key="two"))["total"]
    url = issue(first)
    await call(url + "/completion", {"completed": True, "expected_version": 0}, status=409)
    await call(url + "/completion", {"completed": 1, "expected_version": 1}, status=422)
    done = await call(url + "/completion", {"completed": True, "expected_version": 1})
    assert done["state"]["completed_at"] and not done["state"]["want_to_read"]
    assert not (await call(url + "/completion", {"completed": True, "expected_version": 2}))[
        "changed"
    ]
    assert (await call("/reading?view=read"))["total"] == 1
    assert (await call(url + "/state", key="two"))["state"]["state_version"] == 0
    async with sec_db.begin() as db:
        (await db.get(Issue, first.issue_id)).status = IssueStatus.WANTED
    await call(url + "/want-to-read", {"want_to_read": True, "expected_version": 2}, status=409)
    await call(url + "/completion", {"completed": False, "expected_version": 2})
    assert not (await call("/reading?view=read"))["items"]


async def test_progress_keeps_series_and_arc_positions_separate(library):
    call, (first, second, _), sid = library
    payload = await position(call, first, sid)
    settled = await call(issue(first) + "/progress", payload)
    assert settled["state"]["page_index"] == 1 and settled["bookmark"]["issue_id"] == first.issue_id
    assert (await call(issue(first) + "/manifest"))["initial_page_index"] == 1
    assert (await call("/reading"))["items"][0]["issue_id"] == first.issue_id
    await call(issue(first) + "/progress", payload, status=409)
    body = await position(call, second, sid, in_arc=True)
    result = await call(
        issue(second) + "/progress", {**body, "completion_candidate": True, "page_index": 4}
    )
    assert result["state"]["completed_at"]
    assert (await call(series(sid)))["issue_id"] == first.issue_id
    assert (await call(arc(second)))["entry_id"] == second.id
    assert not (await call(arc(second), key="two"))["saved"]
    assert not (await call(series(sid), key="two"))["saved"]
    body = await position(call, second, sid, in_arc=True)
    result = await call(
        issue(second) + "/progress", {**body, "reread_started": True, "page_index": 0}
    )
    assert not result["state"]["completed_at"]


async def test_browser_and_api_share_one_state_and_bookmark(library, sec_db, sec_app):
    call, (first, _, _), sid = library
    async with sec_db() as db:
        owner = await db.scalar(select(User).where(User.username == "one"))
    request = Request({"type": "http", "app": sec_app})
    url = issue(first)
    await call(url + "/progress", await position(call, first, sid))
    response = await reader.reader_manifest(request, first.issue_id, owner)
    manifest = ReaderManifestResponse.model_validate_json(response.body)
    assert manifest.initial_page_index == 1 and manifest.state.state_version == 1
    previous = await position(call, first, sid)
    result = await reader.reader_progress(
        request,
        first.issue_id,
        ReaderProgressUpdate(
            revision=manifest.revision, page_count=5, page_index=3, reading_series_id=sid
        ),
        owner,
    )
    assert result.series_bookmark_saved
    assert (await call(url + "/manifest"))["initial_page_index"] == 3
    await call(url + "/progress", previous, status=409)
    assert (await call(url + "/state"))["state"]["page_index"] == 3
    assert (await call(series(sid)))["issue_id"] == first.issue_id


async def test_stale_bookmark_rolls_back_progress_even_for_another_issue(library, monkeypatch):
    call, (first, second, _), sid = library
    body = await position(call, first, sid)
    command = {
        "issue_id": second.issue_id,
        "expected_revision": body["bookmark"]["expected_revision"],
    }
    saved = await call(series(sid), command)
    assert saved["issue_id"] == second.issue_id and saved["saved"]
    await call(series(sid), command, status=409)
    emit = AsyncMock()
    monkeypatch.setattr("pullbox.api.v2.reading.emit_reader_events", emit)
    await call(
        issue(first) + "/progress",
        {**body, "completion_candidate": True, "page_index": 4},
        status=409,
    )
    emit.assert_not_awaited()
    assert (await call(issue(first) + "/state"))["state"]["state_version"] == 0
    assert (await call(series(sid)))["issue_id"] == second.issue_id
    command["expected_revision"] = saved["revision"]
    await call(series(sid), command, key="two", status=409)
    await call(series(sid), command, key="read", status=403)


async def test_exact_membership_and_no_substitution_after_detach(library, sec_db):
    call, (first, second, _), sid = library
    body = await position(call, second, sid, in_arc=True)
    command = {
        "issue_id": second.issue_id,
        "entry_id": first.id,
        "expected_revision": body["bookmark"]["expected_revision"],
    }
    await call(arc(first), command, status=409)
    await call(arc(first), {**command, "entry_id": second.id})
    fresh = await position(call, second, sid, in_arc=True)
    async with sec_db.begin() as db:
        (await db.get(IssueStoryArc, second.id)).issue_id = None
    await call(issue(second) + "/progress", fresh, status=409)
    result = await call(arc(first))
    assert result["saved"] and not result["available"] and result["issue_id"] is None
    assert (await call(issue(second) + "/state"))["state"]["state_version"] == 0


async def test_stale_archive_or_invalid_page_never_moves_progress(library, tmp_path):
    call, (first, _, _), sid = library
    body = await position(call, first, sid)
    url = issue(first) + "/progress"
    for invalid in (
        {"page_index": 5},
        {"page_index": -1},
        {"completion_candidate": True},
        {"reread_started": True},
    ):
        await call(url, {**body, **invalid}, status=422)
    await call(url, {**body, "page_count": 32}, status=409)
    _write_cbz(tmp_path / "1.cbz", page_count=4)
    await call(url, body, status=409)
    assert (await call(issue(first) + "/state"))["state"]["state_version"] == 0
    assert not (await call(series(sid)))["saved"]


async def test_two_competing_initial_saves_cannot_overwrite_each_other(library):
    call, (first, _, _), _ = library
    url = issue(first)

    async def attempt(action, field):
        return await call(url + action, {"expected_version": 0, field: True}, status=(200, 409))

    results = await asyncio.gather(
        attempt("/completion", "completed"), attempt("/want-to-read", "want_to_read")
    )
    assert sorted(results) == [200, 409]
    assert (await call(url + "/state"))["state"]["state_version"] == 1
