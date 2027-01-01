"""Offline conflict decisions require the current operator's signed preview."""

import re
import sys
from pathlib import Path

from pullbox.models import Issue
from pullbox.services.auth_service import SESSION_COOKIE_NAME, AuthService
from tests.integration.metadata_identity.test_metadata_conflicts import example
from tests.integration.metadata_identity.test_saved_previews import queue

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
pytest_plugins = ["conftest_security"]
URL = "/utilities/reconcile-metadata"


async def test_conflicts_require_csrf_and_recheck_on_save(
    authenticated_client, sec_db, tmp_path, monkeypatch
):
    from pullbox.utilities import router

    path, iid = await example(sec_db, tmp_path)
    before = path.read_bytes()
    client = authenticated_client
    manager = queue(sec_db)
    monkeypatch.setattr(router, "_queue_manager", manager)
    monkeypatch.setattr(router, "_schedule_dispatch", lambda manager: None)
    headers = {
        "HX-Request": "true",
        "Origin": "http://testserver",
        "X-CSRF-Token": AuthService.get_csrf_token_from_session(
            client.cookies[SESSION_COOKIE_NAME]
        ),
    }
    endpoint = URL + "/conflicts/preview"
    assert (await client.post(endpoint)).status_code == 403
    queued = await client.post(endpoint, headers=headers, data={"conflict_q": "Example"})
    assert queued.status_code == 200
    link = queued.headers["HX-Redirect"]
    run = link.split("conflict_run=")[1].split("#")[0]
    assert "Queued" in (await client.get(link)).text
    await manager.dispatch_next()
    assert run in (await client.get(URL)).text
    view = await client.get(link)
    assert "no-store" in view.headers["cache-control"]
    assert "File summary" in view.text and "Original" in view.text
    assert str(tmp_path) not in view.text
    token = re.search(r'name="conflict_token" value="([^"]+)"', view.text).group(1)
    data = {
        "conflict_run": run,
        "conflict_token": token,
        "selected": f"{iid}:issue.description:ComicInfo.xml",
    }
    save = URL + "/conflicts/resolve"
    assert (await client.post(save, data=data)).status_code == 403
    forged = await client.post(
        save, data={**data, "selected": f"{iid}:issue.description:Other"}, headers=headers
    )
    assert "not saved" in forged.text
    async with sec_db() as db:
        assert (await db.get(Issue, iid)).description == "Original"
    accepted = await client.post(save, data=data, headers=headers)
    receipt = await client.get(accepted.headers["HX-Redirect"])
    assert "Library decision saved" in receipt.text
    assert "not saved" in (await client.post(save, data=data, headers=headers)).text
    async with sec_db() as db:
        assert (await db.get(Issue, iid)).description == "File summary"
    assert path.read_bytes() == before
