"""One-file Rescan decisions use the same size receipt as metadata sync."""

import os

import pytest

from pullbox.models.config import SystemConfig
from pullbox.models.library import LibraryFile
from pullbox.services.archive_metadata_binding import (
    inspect_archive_metadata_target,
    read_archive_metadata_binding,
)
from pullbox.services.metadata_sync_exemption import KEY, checked_sync_limit
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_metadata_sources_api import csrf
from tests.integration.metadata_identity.test_rescan_identity import _plan
from tests.integration.metadata_identity.test_rescan_size import LIMIT, seed

pytest_plugins = ["conftest_security"]


@pytest.mark.parametrize(
    "case",
    [
        "once",
        "remember",
        "legacy",
        "placement",
        "changed",
        "limit",
        "unsafe",
        "referenced",
        "unverified",
        "conflict",
    ],
)
async def test_scoped_rescan_size_decision(authenticated_client, sec_db, tmp_path, case):
    from pullbox.models.series import Series

    client = authenticated_client
    sid, fid, path = await seed(sec_db, tmp_path, case)
    url = f"/api/v1/series/{sid}/rescan"
    before = path.read_bytes()
    report = (await client.get(url)).json()
    assert report["counts"] == {"review": 1}, report
    item = report["items"][0]
    if case in {"unsafe", "referenced", "unverified"}:
        assert not item.get("size_review")
        return
    assert item["size_review"]["limit_bytes"] == LIMIT
    assert item["size_review"]["expanded_bytes"] > LIMIT
    assert item["size_review"]["sync_only"] == (case == "legacy")
    request = {"job_id": report["job"]["id"], "item_id": item["id"], "remember": case != "once"}
    route = url + "/allow-size"
    assert (await client.post(route, json=request)).status_code == 403
    assert (
        await client.post(route, headers=csrf(client), json={**request, "limit": 1})
    ).status_code == 422
    if case == "changed":
        st = path.stat()
        path.write_bytes(before.replace(b"x" * 500, b"y" * 500, 1))
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    if case == "limit":
        async with sec_db.begin() as session:
            (await session.get(SystemConfig, "archive_size_limit_mb")).value = "2"
    response = await client.post(route, headers=csrf(client), json=request)
    if case in {"changed", "limit"}:
        assert response.status_code == 409, response.text
        async with sec_db() as session:
            assert KEY not in (await session.get(LibraryFile, fid)).naming_snapshot
        return
    assert response.status_code == 200, response.text
    assert (await client.post(route, headers=csrf(client), json=request)).status_code == 409
    if case == "conflict":
        report = (await client.get(url)).json()
        assert report["counts"] == {"review": 1}
        assert not report["items"][0]["size_review"] and "Metron" in report["items"][0]["reason"]
        async with sec_db() as session:
            assert KEY not in (await session.get(LibraryFile, fid)).naming_snapshot
        return
    assert (await client.get(url)).json()["counts"] == {"unchanged": 1}
    async with sec_db() as session:
        file = await session.get(LibraryFile, fid)
        series = await session.get(Series, sid)
        planned = await _plan(session, series)
        target = await inspect_archive_metadata_target(
            await read_archive_metadata_binding(session, fid)
        )
        budget = await checked_sync_limit(file, target, "2" * 64, LIMIT)
        assert (await session.get(SystemConfig, "archive_size_limit_mb")).value == "1"
        if case == "once":
            assert not budget and KEY not in file.naming_snapshot and planned["size_review"]
        else:
            assert budget and budget > LIMIT
            assert file.naming_snapshot[KEY]["scope"] == "rescan_sync"
            assert planned["outcome"] == "register", planned
            from pullbox.services.metadata_sync_exemption import revoke

            await revoke(session, file.issue_id, file.id)
            assert (await _plan(session, series))["size_review"]
    assert path.read_bytes() == before
