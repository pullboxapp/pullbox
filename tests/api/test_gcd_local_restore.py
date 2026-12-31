"""Re-selecting a previously validated catalog changes settings, not the dump files."""

import asyncio
import hashlib
import sqlite3
from contextlib import closing

import pytest

from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.services import gcd_local_activation
from tests.api.test_gcd_local import URL, activate, gcd_dump, search
from tests.api.test_gcd_local_catalog_status import STATUS, _revision
from tests.api.test_metadata_sources_api import csrf, policy

pytest_plugins = ["conftest_security"]
RESTORE = STATUS + "/restore"


async def two_catalogs(client, tmp_path):
    first, second = (gcd_dump(tmp_path / name) for name in ("first.db", "second.db"))
    with closing(sqlite3.connect(second)) as db, db:
        db.execute(
            "UPDATE gcd_series SET name='Replacement', sort_name='Replacement' WHERE id=2999"
        )
    revision = await _revision(client)
    for path in (first, second):
        response = await activate(client, path, revision)
        assert response.status_code == 200, response.text
        revision = response.json()["revision"]
    return (
        first,
        second,
        {"revision": revision, "previous_sha256": hashlib.sha256(first.read_bytes()).hexdigest()},
    )


@pytest.mark.parametrize("interruption", ["file_changed", "disconnected"])
async def test_candidate_must_still_be_valid_when_the_settings_lock_is_acquired(
    authenticated_client, tmp_path, monkeypatch, interruption
):
    from pullbox.api.v1 import metadata_sources

    client = authenticated_client
    _, active, body = await two_catalogs(client, tmp_path)
    candidate = gcd_dump(tmp_path / "candidate.db")
    history = (await client.get(STATUS)).json()
    saved_policy = metadata_sources.save_source_policy
    locked = asyncio.Event()
    observed = asyncio.Event()

    async def interrupt(*args, **kwargs):
        result = await saved_policy(*args, **kwargs)
        locked.set()
        if interruption == "file_changed":
            candidate.touch()
        else:
            await asyncio.wait_for(observed.wait(), timeout=2)
        return result

    async def disconnected_after_lock(_request):
        await locked.wait()
        observed.set()

    monkeypatch.setattr(metadata_sources, "save_source_policy", interrupt)
    if interruption == "disconnected":
        monkeypatch.setattr(metadata_sources, "_wait_for_gcd_disconnect", disconnected_after_lock)
    response = await activate(client, candidate, body["revision"])
    assert locked.is_set() and response.status_code == 400, response.text
    assert str(tmp_path) not in response.text
    assert (await client.get(STATUS)).json() == history
    policy_row = next(
        r
        for r in (await client.get("/api/v1/metadata/sources")).json()
        if r["source"] == "gcd_local"
    )
    assert policy_row["settings"]["database_path"] == str(active)
    assert (await search(client, "Replacement")).json()["results"][0]["external_id"] == "2999"


@pytest.mark.parametrize("outgoing", ["missing", "changed", "healthy", "both_missing"])
async def test_replacement_keeps_the_last_usable_restore_choice(
    authenticated_client, tmp_path, outgoing
):
    client = authenticated_client
    first, second, body = await two_catalogs(client, tmp_path)
    third = gcd_dump(tmp_path / "third.db")
    if outgoing in {"missing", "both_missing"}:
        second.unlink()
    elif outgoing == "changed":
        with closing(sqlite3.connect(second)) as db, db:
            db.execute("UPDATE gcd_series SET year_began=2001")
    if outgoing == "both_missing":
        first.unlink()
    saved = await activate(client, third, body["revision"])
    assert saved.status_code == 200, saved.text
    history = (await client.get(STATUS)).json()
    assert history["current"]["file_name"] == third.name
    expected = first if outgoing in {"missing", "changed"} else second
    assert history["previous"]["file_name"] == expected.name
    restored = await client.post(
        RESTORE,
        json={"revision": history["revision"], "previous_sha256": history["previous"]["sha256"]},
        headers=csrf(client),
    )
    if outgoing == "both_missing":
        assert restored.status_code == 409
        assert (await client.get(STATUS)).json() == history
    else:
        assert restored.status_code == 200, restored.text
        assert restored.json()["settings"]["database_path"] == str(expected)


async def test_restore_swaps_catalogs_and_search_without_touching_dump_files(
    authenticated_client, tmp_path
):
    client = authenticated_client
    first, second, body = await two_catalogs(client, tmp_path)

    def evidence():
        return [
            (p.stat().st_ino, p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
            for p in (first, second)
        ]

    files = evidence()
    assert (await search(client)).json()["results"] == []
    history = (await client.get(STATUS)).json()
    restored = await client.post(RESTORE, json=body, headers=csrf(client))
    assert restored.status_code == 200, restored.text
    assert history["revision"] == body["revision"]
    assert restored.json()["revision"] == body["revision"] + 1
    assert restored.json()["settings"]["database_path"] == str(first)
    assert restored.json()["priority"] == 5
    assert (await search(client)).json()["results"][0]["external_id"] == "2999"
    updated = (await client.get(STATUS)).json()
    assert updated["current"] == history["previous"] and updated["previous"] == history["current"]
    assert (await client.post(RESTORE, json=body, headers=csrf(client))).status_code == 409
    assert (await client.get(STATUS)).json() == updated
    assert evidence() == files


async def test_mount_check_cannot_overwrite_a_more_recent_replacement(
    authenticated_client, tmp_path, monkeypatch
):
    client = authenticated_client
    first, second, body = await two_catalogs(client, tmp_path)
    second.unlink()
    third, fourth = (gcd_dump(tmp_path / name) for name in ("third.db", "fourth.db"))
    check = gcd_local_activation._bounded_mounted_state
    replaced = False

    async def concurrent_replacement(snapshot, *, allow_validation=True):
        nonlocal replaced
        if not replaced and snapshot.path == str(second):
            replaced = True
            newer = await activate(client, fourth, body["revision"])
            assert newer.status_code == 200, newer.text
        return await check(snapshot, allow_validation=allow_validation)

    monkeypatch.setattr(gcd_local_activation, "_bounded_mounted_state", concurrent_replacement)
    stale = await activate(client, third, body["revision"])
    assert replaced and stale.status_code == 409
    history = (await client.get(STATUS)).json()
    assert history["current"]["file_name"] == fourth.name
    assert history["previous"]["file_name"] == first.name


@pytest.mark.parametrize(
    "condition", ["missing", "changed", "symlink", "stale", "wrong-fingerprint", "disabled"]
)
async def test_invalid_restore_preserves_saved_policy_and_catalogs(
    authenticated_client, tmp_path, condition
):
    client = authenticated_client
    first, second, body = await two_catalogs(client, tmp_path)
    if condition == "missing":
        first.unlink()
    elif condition == "changed":
        with closing(sqlite3.connect(first)) as db, db:
            db.execute("UPDATE gcd_series SET year_began=2000")
    elif condition == "symlink":
        first.rename(tmp_path / "moved.db")
        first.symlink_to(second)
    elif condition == "stale":
        assert (await activate(client, second, body["revision"])).status_code == 200
    elif condition == "wrong-fingerprint":
        body["previous_sha256"] = "0" * 64
    else:
        disabled = await client.put(
            URL,
            json=policy(
                revision=body["revision"], enabled=False, settings={"database_path": str(second)}
            ),
            headers=csrf(client),
        )
        body["revision"] = disabled.json()["revision"]
    history = (await client.get(STATUS)).json()
    response = await client.post(RESTORE, json=body, headers=csrf(client))
    assert response.status_code == 409, response.text
    assert str(tmp_path) not in response.text
    assert (await client.get(STATUS)).json() == history


async def test_restore_requires_operator_csrf_and_never_accepts_client_paths(
    authenticated_client, unauthenticated_client, sec_api_key
):
    body = {"revision": 0, "previous_sha256": "a" * 64}
    assert (
        await unauthenticated_client.post(RESTORE, json=body, headers={"X-API-Key": sec_api_key})
    ).status_code in {401, 403}
    assert (await authenticated_client.post(RESTORE, json=body)).status_code == 403
    for key in ("path", "credential"):
        assert (
            await authenticated_client.post(
                RESTORE, json={**body, key: "unexpected"}, headers=csrf(authenticated_client)
            )
        ).status_code == 422


@pytest.mark.parametrize("race", ["catalog_removed", "source_reconfigured", "slow_final_check"])
async def test_restore_preflight_is_not_authority_to_overwrite_later_changes(
    authenticated_client, tmp_path, monkeypatch, race
):
    client = authenticated_client
    first, second, body = await two_catalogs(client, tmp_path)
    expected_revision = body["revision"]
    if race == "slow_final_check":
        release = asyncio.Event()
        checked = asyncio.Event()

        mounted_state = gcd_local_activation._mounted_state

        async def wait_for_mount(snapshot, *, allow_validation=True):
            if allow_validation:
                return await mounted_state(snapshot)
            await release.wait()
            checked.set()
            return "matches"

        monkeypatch.setattr(gcd_local_activation, "_mounted_state", wait_for_mount)
    else:
        check = GcdLocalSource.check

        async def check_then_change(source):
            await check(source)
            if source.snapshot.path == str(first):
                if race == "catalog_removed":
                    first.unlink()
                else:
                    assert (await activate(client, second, body["revision"])).status_code == 200

        monkeypatch.setattr(GcdLocalSource, "check", check_then_change)
        if race == "source_reconfigured":
            expected_revision += 1
    try:
        response = await asyncio.wait_for(
            client.post(RESTORE, json=body, headers=csrf(client)), timeout=5
        )
        assert response.status_code == 409, response.text
    finally:
        if race == "slow_final_check":
            release.set()
            await asyncio.wait_for(checked.wait(), timeout=2)
    history = (await client.get(STATUS)).json()
    assert history["revision"] == expected_revision
    assert history["current"]["file_name"] == second.name
    assert history["previous"]["file_name"] == first.name
