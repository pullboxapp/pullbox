"""The operator can identify the saved dump without exposing raw file descriptors."""

import hashlib
import sqlite3
from contextlib import closing
from types import SimpleNamespace

from pullbox.models.config import SystemConfig
from pullbox.providers.metadata.gcd_local_database import GcdSnapshot
from pullbox.services.gcd_local_activation import PREVIOUS_KEY
from tests.api.test_gcd_local import URL, activate, gcd_dump
from tests.api.test_metadata_sources_api import csrf, policy

pytest_plugins = ["conftest_security"]
STATUS = URL + "/catalogs"


async def _revision(client):
    response = await client.get("/api/v1/metadata/sources")
    assert response.status_code == 200
    return next(item["revision"] for item in response.json() if item["source"] == "gcd_local")


async def test_rechecking_or_replacing_same_path_preserves_last_distinct_catalog(
    authenticated_client, sec_db, tmp_path
):
    a, b = (gcd_dump(tmp_path / name) for name in ("first.db", "second.db"))
    revision = await _revision(authenticated_client)
    for path in (a, b, b):
        result = await activate(authenticated_client, path, revision)
        assert result.status_code == 200, result.text
        revision = result.json()["revision"]
    async with sec_db() as session:
        previous = await session.get(SystemConfig, PREVIOUS_KEY)
        assert GcdSnapshot.model_validate_json(previous.value).path == str(a)
    with closing(sqlite3.connect(b)) as db, db:
        db.execute("UPDATE gcd_series SET name='Replacement' WHERE id=2999")
    assert (await activate(authenticated_client, b, revision)).status_code == 200
    async with sec_db() as session:
        previous = await session.get(SystemConfig, PREVIOUS_KEY)
        assert GcdSnapshot.model_validate_json(previous.value).path == str(a)


async def test_catalog_status_distinguishes_saved_evidence_from_current_file(
    authenticated_client, tmp_path, monkeypatch
):
    async def status():
        result = await authenticated_client.get(STATUS)
        assert result.status_code == 200
        assert str(tmp_path) not in result.text and "signature" not in result.text
        assert "no-store" in result.headers["cache-control"].split(", ")
        return result.json()

    assert (await status())["current"] is None
    path = gcd_dump(tmp_path / "original.db")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    activation = await activate(authenticated_client, path, await _revision(authenticated_client))
    assert activation.status_code == 200, activation.text

    def unexpected_hash(*args, **kwargs):
        raise AssertionError("Reading catalog status must not rehash a mounted dump")

    monkeypatch.setattr(
        "pullbox.providers.metadata.gcd_local_database.hashlib",
        SimpleNamespace(sha256=unexpected_hash),
    )
    monkeypatch.setattr(
        "pullbox.providers.metadata.gcd_local_database.open_readonly", unexpected_hash
    )
    saved = await status()
    current = saved["current"]
    assert saved["previous"] is None
    assert current["file_name"] == path.name and current["file_state"] == "matches"
    assert current["sha256"] == digest and current["size_bytes"] == path.stat().st_size
    assert current["validated_at"] and current["modified_at"]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE gcd_series SET name='Modified' WHERE id=2999")
    assert (await status())["current"] == {**current, "file_state": "changed"}
    path.unlink()
    assert (await status())["current"] == {**current, "file_state": "missing"}
    response = await authenticated_client.put(
        URL,
        json=policy(
            revision=activation.json()["revision"],
            enabled=False,
            settings={"database_path": str(path)},
        ),
        headers=csrf(authenticated_client),
    )
    assert response.status_code == 200
    assert (await status())["current"] == {**current, "file_state": "not_checked"}


async def test_catalog_status_requires_interactive_operator(unauthenticated_client, sec_api_key):
    for headers in ({}, {"X-API-Key": sec_api_key}):
        assert (await unauthenticated_client.get(STATUS, headers=headers)).status_code in (401, 403)
