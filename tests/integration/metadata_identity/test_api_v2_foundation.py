"""Exercise both API versions against the same disposable library."""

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

KEYS = "/api/v2/auth/apikeys"
LEGACY = "/api/v1/auth/apikeys"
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
    assert data["key"].startswith("pb_k2_")
    assert data["api_key"]["scopes"] == scopes
    return {"X-API-Key": data["key"]}, data["api_key"]["id"]


async def test_versions_and_revocation(authenticated_client, unauthenticated_client, sec_api_key):
    browser, client = authenticated_client, unauthenticated_client
    legacy = {"X-API-Key": sec_api_key}
    old = await client.get("/api/v1/library/stats", headers=legacy)
    assert old.status_code == 200
    assert (await client.get(STATS, headers=legacy)).status_code == 401
    key, kid = await issue_key(browser, ["read"])
    assert (await browser.get(STATS)).status_code == 401
    assert (await browser.get("/api/v1/library/stats", headers=key)).status_code == 401
    operations = (await client.get(CAPABILITIES, headers=key)).json()["operations"]
    assert {
        f"GET {CAPABILITIES}",
        f"GET {STATS}",
        "GET /api/v2/series",
        "GET /api/v2/issues",
        "GET /api/v2/story-arcs",
    } <= set(operations)
    assert all(operation.startswith("GET ") for operation in operations)
    assert (await client.get("/api/v1/library/stats", headers=key)).status_code == 401
    stats = await client.get(STATS, headers=key)
    assert stats.status_code == 200 and stats.json() == old.json()
    registry = await browser.get(LEGACY)
    assert key["X-API-Key"] not in registry.text and "key_hash" not in registry.text
    assert {k["id"]: k.get("scopes") for k in registry.json()}[kid] == ["read"]
    assert "scopes" not in next(k for k in registry.json() if k["id"] != kid)
    assert (await browser.delete(f"{LEGACY}/{kid}", headers=csrf(browser))).status_code == 204
    assert (await client.get(STATS, headers=key)).status_code == 401
    assert (await client.get("/api/v1/library/stats", headers=legacy)).status_code == 200


async def test_independent_grants_and_expiration(
    authenticated_client, unauthenticated_client, sec_db
):
    client = unauthenticated_client
    for grant in ("metadata:write", "acquisition:write", "library:write", "admin"):
        key, kid = await issue_key(authenticated_client, [grant])
        denied = await client.get(STATS, headers=key)
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "INSUFFICIENT_SCOPE"
        async with sec_db() as db:
            assert (await db.get(APIKey, kid)).last_used_at is None
        info = (await client.get(CAPABILITIES, headers=key)).json()
        assert info["scopes"] == [grant]
        assert info["operations"] == [f"GET {CAPABILITIES}"]
        assert (await client.get(LEGACY, headers=key)).status_code == 401
        assert (
            await client.post(KEYS, headers=key, json={"name": "x", "scopes": ["read"]})
        ).status_code == 401
        async with sec_db.begin() as db:
            record = await db.get(APIKey, kid)
            assert record.last_used_at is not None
            record.expires_at = datetime.now(UTC) - timedelta(days=1)
        assert (await client.get(CAPABILITIES, headers=key)).status_code == 401


async def test_invalid_saved_permissions_and_disabled_owner(
    authenticated_client, unauthenticated_client, sec_db
):
    key, kid = await issue_key(authenticated_client, ["read"])
    for bad in (None, [], ["read", "unknown"], ["read", "read"], {"read": True}):
        async with sec_db.begin() as db:
            (await db.get(APIKey, kid)).scopes = bad
        assert (await unauthenticated_client.get(CAPABILITIES, headers=key)).status_code == 401
    async with sec_db.begin() as db:
        record = await db.get(APIKey, kid)
        record.scopes = ["read"]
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
        {"scopes": ["read", "read"]},
        {"scopes": ["invalid-grant"]},
        {"scopes": ["read"], "unknown": True},
        {"scopes": None},
    ):
        result = await client.post(KEYS, headers=csrf(client), json={"name": "test", **fields})
        assert result.status_code == 422
        assert result.json()["error"]["code"] == "VALIDATION_ERROR"
        assert "invalid-grant" not in result.text
    body = {"name": "Test", "scopes": ["read"]}
    assert (await client.post(KEYS, json=body)).status_code == 403
    assert (await client.post(LEGACY, headers=csrf(client), json=body)).status_code == 422
    async with sec_db() as db:
        assert await db.scalar(select(APIKey.id)) is None
    key, _ = await issue_key(client, ["read", "metadata:write"])
    assert (await unauthenticated_client.get(STATS, headers=key)).status_code == 200


async def test_v2_contract_and_v1_isolation(sec_app, unauthenticated_client, sec_api_key):
    client = unauthenticated_client
    paths = sec_app.openapi()["paths"]
    assert KEYS not in paths
    operation = paths[STATS]["get"]
    assert operation["security"] and operation["x-required-scopes"] == ["read"]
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


async def test_v1_list_preserves_catalog_state(unauthenticated_client, sec_api_key, sec_db):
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
    headers = {"X-API-Key": sec_api_key}
    page = (await unauthenticated_client.get("/api/v1/series", headers=headers)).json()
    assert page["total"] == len(IssueCatalogState)
    for row in page["items"]:
        detail = (
            await unauthenticated_client.get(f"/api/v1/series/{row['id']}", headers=headers)
        ).json()
        assert row["issue_catalog_state"] == row["title"]
        assert row["issue_catalog_last_checked_at"]
        for field in row:
            if field.startswith("issue_catalog_"):
                assert row[field] == detail[field]
