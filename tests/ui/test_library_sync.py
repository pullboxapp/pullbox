"""Manual synchronization is an explicit, signed operator action."""

import re
import sys
from pathlib import Path

from pullbox.services.auth_service import SESSION_COOKIE_NAME, AuthService
from tests.integration.metadata_identity.test_library_sync import library, manager

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
pytest_plugins = ["conftest_security"]
URL = "/utilities/synchronize-metadata"


async def test_utilities_count_includes_sync_on_tab_return(authenticated_client):
    response = await authenticated_client.get(
        "/htmx/utilities/utilities", headers={"HX-Request": "true"}
    )
    assert response.status_code == 200
    assert f'href="{URL}"' in response.text
    cards = response.text.count('data-testid="utilities-overview-card-')
    assert f"{cards} available" in response.text


async def test_sync_uses_a_separate_preview_and_explicit_write(
    authenticated_client, sec_db, tmp_path, monkeypatch
):
    from pullbox.utilities import router

    client = authenticated_client
    jobs = manager(sec_db)
    monkeypatch.setattr(router, "_queue_manager", jobs)
    monkeypatch.setattr(router, "_schedule_dispatch", lambda manager: None)
    path, sid, iid = await library(sec_db, tmp_path)
    before = path.read_bytes()
    headers = {
        "HX-Request": "true",
        "Origin": "http://testserver",
        "X-CSRF-Token": AuthService.get_csrf_token_from_session(
            client.cookies[SESSION_COOKIE_NAME]
        ),
    }
    assert (await client.get(URL)).status_code == 200
    assert (await client.post(URL + "/preview")).status_code == 403
    queued = await client.post(URL + "/preview", headers=headers, data={"query": "Example"})
    link = queued.headers["HX-Redirect"]
    assert "Queued" in (await client.get(link)).text
    await jobs.dispatch_next()
    view = await client.get(link)
    assert "no-store" in view.headers["cache-control"]
    assert "example.cbz" in view.text and "series.json" in view.text
    assert str(tmp_path) not in view.text
    token = re.search(r'name="token" value="([^"]+)"', view.text).group(1)
    data = {"run": link.split("run=")[1], "token": token, "selected": str(-sid)}
    assert (await client.post(URL + "/apply", data=data)).status_code == 403
    for override in (
        {"selected": ""},
        {"selected": str(iid + 111)},
        {"token": "forged"},
        {"result": "ready"},
    ):
        failed = await client.post(URL + "/apply", headers=headers, data={**data, **override})
        assert "Nothing was queued" in failed.text
    accepted = await client.post(URL + "/apply", headers=headers, data=data)
    receipt = accepted.headers["HX-Redirect"]
    assert "Queued" in (await client.get(receipt)).text
    assert (
        "Nothing was queued" in (await client.post(URL + "/apply", headers=headers, data=data)).text
    )
    sidecar = path.parent / "series.json"
    assert not sidecar.exists()
    await jobs.dispatch_next()
    assert "Written" in (await client.get(receipt)).text
    assert path.read_bytes() == before and sidecar.exists()
