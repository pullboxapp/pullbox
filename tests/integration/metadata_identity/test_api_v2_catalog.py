"""Exercise catalog endpoints through the real authentication and database layers."""

import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import event

from pullbox.core.api_keys import ApiScope
from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, Series
from pullbox.models.library import FileFormat, LibraryFile, LibraryRoot
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.series import IssueCatalogState
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcLifecycle,
    StoryArcResolutionState,
)
from pullbox.services.auth_service import AuthService

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
pytest_plugins = ["conftest_security"]

API = "/api/v2"


@pytest.fixture
def sec_db(identity_probe_db):
    return identity_probe_db[1]


@pytest.fixture
async def catalog(sec_db, sec_user, unauthenticated_client):
    async with sec_db.begin() as db:
        key, _ = await AuthService.generate_api_key(
            db, sec_user.id, "reader", scopes=[ApiScope.READ]
        )
        db.add_all(
            [
                Series(
                    id=1,
                    title="Night & Day",
                    sort_title="Night & Day",
                    language="en",
                    issue_count=8,
                    issue_catalog_state=IssueCatalogState.PARTIAL,
                ),
                Series(id=2, title="Elsewhere", sort_title="Elsewhere", monitored=True),
                StoryArc(id=3, name="A Crossing", normalized_name="a crossing"),
                StoryArc(
                    id=4,
                    name="Earlier",
                    normalized_name="earlier",
                    lifecycle=StoryArcLifecycle.ARCHIVED,
                ),
                LibraryRoot(id=1, name="root", path="/not-for-api"),
            ]
        )
        await db.flush()
        db.add_all(
            [
                Issue(
                    id=10,
                    series_id=1,
                    issue_number=1,
                    issue_number_text="1A",
                    page_count=32,
                    title="Chapter one",
                    store_date=datetime(2026, 4, 1).date(),
                ),
                Issue(id=11, series_id=1, issue_number=-1, issue_number_text="-1"),
                Issue(id=12, series_id=2, issue_number=0.5, issue_number_text="0.5"),
            ]
        )
        await db.flush()
        db.add_all(
            [
                SeriesExternalIdentity(
                    series_id=1,
                    identity_namespace=IdentityNamespace.GCD,
                    external_id="321",
                    verification_state=IdentityVerificationState.VERIFIED,
                    evidence_kind=IdentityEvidenceKind.USER_SELECTION,
                ),
                SeriesExternalIdentity(
                    series_id=1,
                    identity_namespace=IdentityNamespace.METRON,
                    external_id="112",
                    verification_state=IdentityVerificationState.STALE,
                    evidence_kind=IdentityEvidenceKind.USER_SELECTION,
                ),
                IssueExternalIdentity(
                    issue_id=10,
                    identity_namespace=IdentityNamespace.GCD,
                    external_id="654",
                    verification_state=IdentityVerificationState.VERIFIED,
                    evidence_kind=IdentityEvidenceKind.USER_SELECTION,
                ),
                LibraryFile(
                    issue_id=10,
                    file_path="/not-for-api/example.cbz",
                    file_name="example.cbz",
                    file_size=99,
                    file_hash="private-digest",
                    file_format=FileFormat.CBZ,
                    page_count=37,
                    file_modified_at=datetime.now(UTC),
                    library_root_id=1,
                ),
                IssueStoryArc(
                    story_arc_id=3,
                    issue_id=10,
                    sequence_number=2,
                    source_ordinal=2,
                    resolution_state=StoryArcResolutionState.RESOLVED,
                ),
                IssueStoryArc(
                    story_arc_id=3,
                    issue_id=None,
                    sequence_number=1,
                    source_ordinal=1,
                    resolution_state=StoryArcResolutionState.RESOLVED,
                    source_issue_number_text="0",
                ),
            ]
        )
    unauthenticated_client.headers["X-API-Key"] = key
    return unauthenticated_client


async def get(client, path):
    response = await client.get(API + path)
    assert response.status_code == 200, response.text[:250]
    assert "/not-for-api" not in response.text and "private-digest" not in response.text
    return response.json()


async def test_series_and_issue_contract(catalog):
    page = await get(catalog, "/series?limit=1")
    assert page["total"] == 2 and page["has_more"]
    assert page["items"][0]["title"] == "Elsewhere"
    first = await get(catalog, "/series/1")
    assert first["issue_count"] == 8 and first["library_issue_count"] == 2
    assert first["catalog_state"] == "partial" and first["provider_ids"] == {"gcd": "321"}
    assert first["metadata"]["language"] == "en"
    assert (await get(catalog, "/series?monitored=true"))["items"] == page["items"]
    issues = await get(catalog, "/series/1/issues")
    assert [item["number"] for item in issues["items"]] == ["-1", "1A"]
    assert (await get(catalog, "/issues?series_id=1")) == issues
    issue = await get(catalog, "/issues/10")
    assert issue["provider_ids"] == {"gcd": "654"}
    assert issue["number"] == "1A" and issue["store_date"] == "2026-04-01"
    assert issue["catalog_page_count"] == 32
    assert [f["page_count"] for f in issue["files"]] == [37]
    assert (await get(catalog, "/issues/12"))["number"] == "0.5"
    assert (await get(catalog, "/issues/11"))["files"] == []


async def test_arc_contract(catalog):
    page = await get(catalog, "/story-arcs")
    assert page["total"] == 1 and page["items"][0]["title"] == "A Crossing"
    assert (await get(catalog, "/story-arcs?lifecycle=archived"))["items"][0]["id"] == 4
    arc = await get(catalog, "/story-arcs/3")
    assert arc["membership_count"] == 2 and arc["resolved_count"] == 1
    members = await get(catalog, "/story-arcs/3/memberships")
    missing, confirmed = members["items"]
    assert missing["resolution_state"] == "missing" and missing["issue_id"] is None
    assert confirmed["issue_id"] == 10 and confirmed["sequence_number"] == 2
    assert (await get(catalog, "/issues/10"))["memberships"][0]["arc_id"] == 3


async def test_paging_permissions_and_parent_checks(catalog, sec_user, sec_db, identity_probe_db):
    for path in (
        "/series/99",
        "/issues/99",
        "/story-arcs/99",
        "/series/99/issues",
        "/story-arcs/99/memberships",
    ):
        assert (await catalog.get(API + path)).status_code == 404
    for path in (
        "/series?limit=201",
        "/issues?offset=-1",
        "/series?unknown=1",
        "/story-arcs?limit=0",
    ):
        assert (await catalog.get(API + path)).status_code == 422
    assert (await get(catalog, "/series?offset=99"))["total"] == 2
    engine = identity_probe_db[0].sync_engine
    calls = []

    def track(*args):
        calls.append(args[2])

    event.listen(engine, "before_cursor_execute", track)
    try:
        for path in ("/series", "/issues"):
            calls.clear()
            await get(catalog, path + "?limit=1")
            count = len(calls)
            calls.clear()
            await get(catalog, path)
            assert len(calls) <= count + 1
    finally:
        event.remove(engine, "before_cursor_execute", track)
    async with sec_db.begin() as db:
        other, _ = await AuthService.generate_api_key(
            db, sec_user.id, "other", scopes=[ApiScope.ADMIN]
        )
    for path in ("/series", "/issues/10", "/story-arcs/3/memberships"):
        assert (await catalog.get(API + path, headers={"X-API-Key": other})).status_code == 403


@pytest.fixture
async def writer(catalog, sec_db, sec_user):
    async with sec_db.begin() as db:
        token, _ = await AuthService.generate_api_key(
            db, sec_user.id, "editor", scopes=[ApiScope.READ, ApiScope.METADATA]
        )
    catalog.headers["X-API-Key"] = token
    return catalog


def change(value):
    return {"action": "set", "value": value}


async def patch(client, path, revision, edits, status=200, **extra):
    body = {"expected_revision": revision, "edits": edits, **extra}
    result = await client.patch(API + path, json=body)
    assert result.status_code == status, result.text[:250]
    return result.json()


async def test_write_grants_are_independent(catalog, sec_db, sec_user, sec_app):
    paths = sec_app.openapi()["paths"]
    for name in ("series/{series_id}", "issues/{issue_id}", "story-arcs/{arc_id}"):
        assert paths[f"{API}/{name}"]["patch"]["x-required-scopes"] == ["read", "metadata:write"]
    for grants in ([ApiScope.READ], [ApiScope.METADATA], [ApiScope.ADMIN]):
        async with sec_db.begin() as db:
            token, _ = await AuthService.generate_api_key(db, sec_user.id, "limited", scopes=grants)
        catalog.headers["X-API-Key"] = token
        await patch(catalog, "/issues/10", "1" * 64, {"title": change("denied")}, 403)
        assert not any(
            op.startswith("PATCH") for op in (await get(catalog, "/capabilities"))["operations"]
        )


async def test_read_edit_reopen_and_stale_replay(writer, sec_db):
    for path, title in (
        ("/series/1", "New series"),
        ("/issues/10", "New issue"),
        ("/story-arcs/3", "New arc"),
    ):
        before = await get(writer, path)
        edits = {"title": change(title)}
        updated = await patch(writer, path, before["revision"], edits)
        assert updated["title"] == title and "title" in updated["protected_fields"]
        assert updated["revision"] != before["revision"]
        assert updated == await get(writer, path)
        stale = await patch(writer, path, before["revision"], {"title": change("wrong")}, 409)
        assert stale["error"]["code"] == "STALE_REVISION"
        assert updated == await get(writer, path)
    async with sec_db() as db:
        assert (await db.get(Series, 1)).title == "New series"
        assert (await db.get(Issue, 10)).title == "New issue"
        assert (await db.get(StoryArc, 3)).name == "New arc"


async def test_library_only_edits_and_protected_blanks(writer, sec_db):
    series = await get(writer, "/series/1")
    updated = await patch(
        writer,
        "/series/1",
        series["revision"],
        {"language": change("fr"), "keywords": change(["Time, again", "Fantasy"])},
    )
    assert updated["metadata"]["language"] == "fr"
    path = "/issues/10"
    issue = await get(writer, path)
    assert issue["metadata"]["keywords"] == ["Time, again", "Fantasy"]
    assert issue["inherited_fields"]["keywords"] == "series"
    updated = await patch(
        writer,
        path,
        issue["revision"],
        {
            "keywords": {"action": "clear"},
            "catalog_page_count": change(49),
            "story_arcs": change([{"name": "Other", "position": 1}]),
        },
    )
    assert not updated["metadata"]["keywords"] and "keywords" in updated["protected_fields"]
    assert "keywords" not in updated["inherited_fields"]
    assert updated["catalog_page_count"] == 49 and updated["files"][0]["page_count"] == 37
    assert "catalog_page_count" in updated["protected_fields"]
    assert "catalog_page_count" in updated["source_labels"]
    assert "page_count" not in updated["source_labels"]
    assert updated["metadata"]["story_arcs"] == [{"name": "Other", "position": 1}]
    assert updated["memberships"] == issue["memberships"]
    assert updated["provider_ids"] == issue["provider_ids"]
    assert updated == await get(writer, path)
    unlocked = await patch(writer, path, updated["revision"], {"keywords": {"action": "reset"}})
    assert unlocked["metadata"]["keywords"] == ["Time, again", "Fantasy"]
    assert "keywords" not in unlocked["protected_fields"]
    async with sec_db() as db:
        file = await db.get(LibraryFile, 1)
        assert (file.page_count, file.file_hash, file.file_path) == (
            37,
            "private-digest",
            "/not-for-api/example.cbz",
        )


async def test_rejects_file_identity_unknown_and_invalid_edits_atomically(writer):
    for path, invalid in (
        ("/issues/10", "issue_number"),
        ("/series/1", "provider_ids"),
        ("/story-arcs/3", "memberships"),
    ):
        before = await get(writer, path)
        revision = before["revision"]
        await patch(
            writer,
            path,
            revision,
            {"title": change("not saved"), invalid: change("not saved")},
            422,
        )
        await patch(
            writer, path, revision, {"title": change("not saved")}, 422, mode="library_and_sidecars"
        )
        await patch(writer, path, revision, {}, 422)
        assert (await get(writer, path)) == before
    before = await get(writer, "/issues/10")
    await patch(
        writer,
        "/issues/10",
        before["revision"],
        {"title": change("not saved"), "store_date": change("2026-02-30")},
        422,
    )
    assert before == await get(writer, "/issues/10")
    arc = await get(writer, "/story-arcs/4")
    await patch(writer, "/story-arcs/4", arc["revision"], {"title": change("archived")}, 409)
