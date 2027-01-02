"""Public API permissions and browser isolation on disposable libraries."""

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import APIRouter
from pydantic import ValidationError
from sqlalchemy import select

from pullbox.api.v2.contracts import Page
from pullbox.api.v2.router import integration_contract
from pullbox.models.series import IssueCatalogState, Series
from pullbox.models.user import APIKey, User
from pullbox.services.auth_service import SESSION_COOKIE_NAME, AuthService

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
pytest_plugins = ["conftest_security"]

KEYS = "/api/v1/auth/apikeys"
CAPABILITIES = "/api/v2/capabilities"
STATS = "/api/v2/library/stats"


@pytest.fixture
def sec_db(identity_probe_db):
    return identity_probe_db[1]


def csrf(client):
    return {
        "X-CSRF-Token": AuthService.get_csrf_token_from_session(client.cookies[SESSION_COOKIE_NAME])
    }


async def issue_key(client, scopes):
    response = await client.post(
        KEYS, json={"name": "Test", "scopes": scopes}, headers=csrf(client)
    )
    assert response.status_code == 201
    assert "no-store" in response.headers["cache-control"].split(", ")
    data = response.json()
    assert data["key"].startswith("pb_k3_")
    assert data["api_key"]["scopes"] == scopes
    return {"X-API-Key": data["key"]}, data["api_key"]["id"]


@pytest.fixture
async def access(unauthenticated_client, authenticated_client):
    keys = {}
    for name, scope in (("read", "library:read"), ("health", "health:read")):
        keys[name], _ = await issue_key(authenticated_client, [scope])

    async def call(path, *, key="read", status=200):
        response = await unauthenticated_client.get("/api/v2" + path, headers=keys[key])
        assert response.status_code == status
        for hidden in (
            "review_key",
            "file_hash",
            "source_digest",
            "file_path",
            "/reference/original",
            "fingerprint",
            "private-value",
        ):
            assert hidden not in response.text
        return response.json()

    return call


async def test_versions_and_revocation(
    authenticated_client, unauthenticated_client, retired_api_key
):
    browser, client = authenticated_client, unauthenticated_client
    legacy = {"X-API-Key": retired_api_key}
    assert (await client.get("/api/v1/library/stats", headers=legacy)).status_code == 401
    old = await browser.get("/api/v1/library/stats")
    assert old.status_code == 200
    assert (await client.get(STATS, headers=legacy)).status_code == 401
    key, kid = await issue_key(browser, ["library:read"])
    assert (await browser.get(STATS)).status_code == 401
    assert (await browser.get("/api/v1/library/stats", headers=key)).status_code == 401
    operations = (await client.get(CAPABILITIES, headers=key)).json()["operations"]
    assert {
        f"GET {CAPABILITIES}",
        f"GET {STATS}",
        "GET /api/v2/series",
        "GET /api/v2/issues",
        "GET /api/v2/story-arcs",
        "GET /api/v2/downloads",
    } <= set(operations)
    assert all(operation.startswith("GET ") for operation in operations)
    assert (await client.get("/api/v1/library/stats", headers=key)).status_code == 401
    stats = await client.get(STATS, headers=key)
    assert stats.status_code == 200 and stats.json() == old.json()
    registry = await browser.get(KEYS)
    assert key["X-API-Key"] not in registry.text and "key_hash" not in registry.text
    assert {k["id"]: k.get("scopes") for k in registry.json()}[kid] == ["library:read"]
    assert next(k for k in registry.json() if k["id"] != kid)["requires_replacement"]
    assert not next(k for k in registry.json() if k["id"] == kid)["requires_replacement"]
    assert (await browser.delete(f"{KEYS}/{kid}", headers=csrf(browser))).status_code == 204
    assert (await client.get(STATS, headers=key)).status_code == 401
    assert (await client.get("/api/v1/library/stats", headers=legacy)).status_code == 401


async def test_independent_grants_and_expiration(
    authenticated_client, unauthenticated_client, sec_db
):
    client = unauthenticated_client
    for grant in ("health:read", "reading:read"):
        key, kid = await issue_key(authenticated_client, [grant])
        denied = await client.get(STATS, headers=key)
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "INSUFFICIENT_SCOPE"
        async with sec_db() as db:
            assert (await db.get(APIKey, kid)).last_used_at is None
        info = (await client.get(CAPABILITIES, headers=key)).json()
        assert info["scopes"] == [grant]
        assert f"GET {CAPABILITIES}" in info["operations"]
        assert f"GET {STATS}" not in info["operations"]
        assert "GET /api/v2/downloads" not in info["operations"]
        assert ("GET /api/v2/health" in info["operations"]) == (grant == "health:read")
        assert ("GET /api/v2/reading" in info["operations"]) == (grant == "reading:read")
        assert (await client.get(KEYS, headers=key)).status_code == 401
        assert (
            await client.post(KEYS, headers=key, json={"name": "x", "scopes": ["library:read"]})
        ).status_code == 401
        async with sec_db.begin() as db:
            record = await db.get(APIKey, kid)
            assert record.last_used_at is not None
            record.expires_at = datetime.now(UTC) - timedelta(days=1)
        assert (await client.get(CAPABILITIES, headers=key)).status_code == 401


async def test_invalid_saved_permissions_and_disabled_owner(
    authenticated_client, unauthenticated_client, sec_db
):
    key, kid = await issue_key(authenticated_client, ["library:read"])
    for bad in (None, [], ["read", "unknown"], ["library:read", "library:read"], {"read": True}):
        async with sec_db.begin() as db:
            (await db.get(APIKey, kid)).scopes = bad
        assert (await unauthenticated_client.get(CAPABILITIES, headers=key)).status_code == 401
    async with sec_db.begin() as db:
        record = await db.get(APIKey, kid)
        record.scopes = ["library:read"]
        (await db.get(User, record.user_id)).is_active = False
    assert (await unauthenticated_client.get(STATS, headers=key)).status_code == 401


def test_public_operation_requires_a_permission_rule():
    router = APIRouter()

    @router.get("/unchecked")
    async def unchecked():
        return {}

    with pytest.raises(RuntimeError, match="permissions: /unchecked"):
        integration_contract(router)


def test_strict_page_contract():
    assert Page().limit == 50
    for invalid in ({"extra": 1}, {"offset": -1}, {"offset": 2**31}, {"limit": 0}, {"limit": 201}):
        with pytest.raises(ValidationError):
            Page.model_validate(invalid)
    page = Page(limit=2, offset=2)
    assert page.result([3, 4], total=5).model_dump() == {
        "items": [3, 4],
        "total": 5,
        "limit": 2,
        "offset": 2,
        "has_more": True,
    }
    assert not page.result([3], total=3).has_more


async def test_explicit_operator_scope_selection(
    authenticated_client, unauthenticated_client, sec_db
):
    client = authenticated_client
    for fields in (
        {},
        {"scopes": []},
        {"scopes": ["library:read", "library:read"]},
        {"scopes": ["invalid-grant"]},
        {"scopes": ["reading:write"]},
        {"scopes": ["read"]},
        {"scopes": ["admin"]},
        {"scopes": ["library:read"], "unknown": True},
        {"scopes": None},
    ):
        result = await client.post(KEYS, headers=csrf(client), json={"name": "test", **fields})
        assert result.status_code == 422
    body = {"name": "Test", "scopes": ["library:read"]}
    assert (await client.post(KEYS, json=body)).status_code == 403
    assert (
        await client.post("/api/v2/auth/apikeys", headers=csrf(client), json=body)
    ).status_code == 404
    async with sec_db() as db:
        assert await db.scalar(select(APIKey.id)) is None
    key, _ = await issue_key(client, ["library:read", "health:read"])
    assert (await unauthenticated_client.get(STATS, headers=key)).status_code == 200


async def test_v2_contract_and_v1_isolation(sec_app, unauthenticated_client, sec_api_key):
    client = unauthenticated_client
    response = await client.get(CAPABILITIES, headers={"X-API-Key": sec_api_key})
    assert response.status_code == 200
    paths = sec_app.openapi()["paths"]
    assert KEYS not in paths
    operation = paths[STATS]["get"]
    assert operation["security"] and operation["x-required-scopes"] == ["library:read"]
    assert set(operation["responses"]) >= {"200", "401", "403", "409", "422", "429"}
    for result, status in (
        (await client.get(STATS), 401),
        (await client.get("/api/v2/unknown"), 404),
        (await client.post(STATS), 405),
    ):
        assert result.status_code == status
        assert result.json()["error"]["code"]
        assert result.headers["x-request-id"]
    assert (await client.get("/api/v1/unknown")).json() == {"detail": "Not Found"}


async def test_v1_list_preserves_catalog_state(authenticated_client, sec_db):
    now = datetime.now(UTC)
    async with sec_db.begin() as db:
        for state in IssueCatalogState:
            db.add(
                Series(
                    title=state.value,
                    sort_title=state.value,
                    issue_catalog_state=state,
                    issue_catalog_last_checked_at=now,
                    issue_catalog_last_synced_at=now,
                    issue_catalog_error="Interrupted"
                    if state == IssueCatalogState.FAILED
                    else None,
                )
            )
    page = (await authenticated_client.get("/api/v1/series")).json()
    assert page["total"] == len(IssueCatalogState)
    for row in page["items"]:
        detail = (await authenticated_client.get(f"/api/v1/series/{row['id']}")).json()
        assert row["issue_catalog_state"] == row["title"]
        assert row["issue_catalog_last_checked_at"]
        for field in row:
            if field.startswith("issue_catalog_"):
                assert row[field] == detail[field]


async def test_existing_scoped_keys_require_replacement(
    authenticated_client, unauthenticated_client, sec_db, sec_user
):
    from pullbox.core.api_keys import hash_api_key

    raw = "pb_k2_" + "b" * 64
    async with sec_db.begin() as db:
        db.add(
            APIKey(
                user_id=sec_user.id,
                name="Old reader",
                key_hash="pb_kh2_" + hash_api_key(raw).split("_")[-1],
                scopes=["reading:read"],
            )
        )
    key = {"X-API-Key": raw}
    assert (await unauthenticated_client.get(CAPABILITIES, headers=key)).status_code == 401
    assert (await authenticated_client.get("/api/v1/series", headers=key)).status_code == 401
    (old,) = (await authenticated_client.get(KEYS)).json()
    assert old["requires_replacement"] and "key_hash" not in old
    assert (
        await authenticated_client.delete(f"{KEYS}/{old['id']}", headers=csrf(authenticated_client))
    ).status_code == 204


async def test_retired_routes_are_not_just_hidden(authenticated_client, unauthenticated_client):
    key, _ = await issue_key(
        authenticated_client, ["library:read", "health:read", "reading:read", "reading:write"]
    )
    for verb, path in (
        ("GET", "/dashboard"),
        ("GET", "/downloads/queue"),
        ("GET", "/downloads/history"),
        ("POST", "/downloads/1/retry"),
        ("POST", "/downloads/1/cancel"),
        ("GET", "/system/tasks"),
        ("GET", "/health/incidents"),
        ("POST", "/import/scans"),
        ("PUT", "/reader/issues/1/progress"),
    ):
        assert (
            await unauthenticated_client.request(verb, "/api/v2" + path, headers=key)
        ).status_code == 404
    assert (await unauthenticated_client.patch("/api/v2/series/1", headers=key)).status_code == 405
    assert (await unauthenticated_client.get("/api/v2/health", headers=key)).status_code == 200
    assert (
        len((await unauthenticated_client.get(CAPABILITIES, headers=key)).json()["operations"])
        == 17
    )
