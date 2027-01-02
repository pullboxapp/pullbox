"""Private API v2 reader contracts, exercised on two disposable users and archives."""

import asyncio

import pytest
from sqlalchemy import select

from pullbox.config import get_settings
from pullbox.core.api_keys import ApiScope
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.reader import IssueReaderState, SeriesReaderBookmark, StoryArcReaderBookmark
from pullbox.services.auth_service import AuthService
from pullbox.services.reader_content_service import ReaderContentService
from tests.integration.metadata_identity.test_api_v2_foundation import issue_key
from tests.integration.metadata_identity.test_api_v2_foundation import sec_db as sec_db
from tests.integration.metadata_identity.test_reader_qualification import _library

pytest_plugins = ["conftest_security"]
ROOT = "/api/v2"
SCOPES = ["reading:read", "reading:write"]


async def test_reading_grants_are_explicit(authenticated_client, unauthenticated_client):
    client = unauthenticated_client
    old, _ = await issue_key(authenticated_client, ["library:read", "health:read"])
    assert (await client.get(ROOT + "/reading", headers=old)).status_code == 403
    for scopes, write in [(["reading:read"], False), (SCOPES, True)]:
        key, _ = await issue_key(authenticated_client, scopes)
        ops = (await client.get(ROOT + "/capabilities", headers=key)).json()["operations"]
        assert "GET /api/v2/reading" in ops
        assert ("PUT /api/v2/reader/issues/{issue_id}/completion" in ops) == write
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


async def test_reads_are_private_side_effect_free_and_gated(library, sec_db, monkeypatch):
    call, (first, _, _), sid = library
    url = issue(first)
    assert (await call(url + "/state", key="read"))["state"]["state_version"] == 0
    await call("/reading?user_id=1", status=422)
    await call("/reading?limit=101", status=422)
    await call("/reading?view=all", status=422)
    await call(url + "/pages/0", status=404)
    body = {"completed": True, "expected_version": 0}
    await call(url + "/completion", body, key="read", status=403)
    await call(url + "/completion", {**body, "user_id": 1}, status=422)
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
