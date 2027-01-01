"""Scoped metadata workflows must share the editor, queue and file approval boundaries."""

import sys
from pathlib import Path
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.core.api_keys import ApiScope
from pullbox.models import Issue, Series
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.services.auth_service import AuthService
from pullbox.utilities import router as queue
from pullbox.utilities.models import UtilityJob
from tests.integration.metadata_identity.test_issue_character_editor import seed_cast
from tests.integration.metadata_identity.test_library_sync import library, manager
from tests.integration.metadata_identity.test_metadata_workflows_qualification import (
    cached_provider,
)
from tests.integration.metadata_identity.test_series_refresh import seed

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
pytest_plugins = ["conftest_security"]
ROOT = "/api/v2"


@pytest.fixture
def sec_db(identity_probe_db):
    return identity_probe_db[1]


@pytest.fixture
async def access(unauthenticated_client, sec_db, sec_user, monkeypatch):
    async with sec_db.begin() as db:
        keys = {}
        for name, scopes in (
            ("read", [ApiScope.READ]),
            ("edit", [ApiScope.READ, ApiScope.METADATA]),
            ("other", [ApiScope.READ, ApiScope.METADATA, ApiScope.LIBRARY]),
            ("full", [ApiScope.READ, ApiScope.METADATA, ApiScope.LIBRARY]),
        ):
            key, _ = await AuthService.generate_api_key(db, sec_user.id, name, scopes=scopes)
            keys[name] = {"X-API-Key": key}
    mgr = manager(sec_db)
    monkeypatch.setattr(queue, "_queue_manager", mgr)
    monkeypatch.setattr(queue, "_schedule_dispatch", lambda manager: None)

    async def call(path, body=None, *, key="full", status=200, method=None):
        res = await unauthenticated_client.request(
            method or ("GET" if body is None else "POST"), ROOT + path, headers=keys[key], json=body
        )
        assert res.status_code == status, (path, res.text[:300])
        for hidden in (
            "review_key",
            "file_hash",
            "source_digest",
            "file_path",
            "/reference/original",
            "fingerprint",
            "private-value",
        ):
            assert hidden not in res.text
        return res.json()

    return call, mgr


async def test_scopes_and_inputs(access, sec_db, sec_app):
    call, _ = access
    ops = (await call("/capabilities", key="edit"))["operations"]
    for family in ("refresh", "reconcile", "synchronize"):
        action = f"/metadata/{family}/preview"
        assert "POST " + ROOT + action in ops
        await call(action, {}, key="read", status=403)
    writes = "/metadata/synchronize/{run_id}/apply"
    assert "POST " + ROOT + writes not in ops
    # A v2 token alias must not rename the existing v1 request schema.
    legacy = "/api/v1/{kind}/{local_id}/metadata-links/locg/confirm"
    content = sec_app.openapi()["paths"][legacy]["post"]["requestBody"]["content"]
    assert content["application/json"]["schema"]["$ref"] == "#/components/schemas/Confirmation"
    for family in ("refresh", "reconcile"):
        assert f"POST {ROOT}/metadata/{family}/{{run_id}}/control" in ops
    assert f"POST {ROOT}/metadata/synchronize/{{run_id}}/control" not in ops
    assert sec_app.openapi()["paths"][ROOT + writes]["post"]["x-required-scopes"] == [
        "read",
        "metadata:write",
        "library:write",
    ]
    for body in (
        {},
        {"series_id": 1, "whole_library": True},
        {"issue_ids": [1]},
        {"series_id": 1, "issue_ids": []},
        {"series_id": 1, "issue_ids": [2, 2]},
        {"series_id": 1, "groups": ["titles,prices"]},
        {"series_id": 1, "groups": []},
        {"series_id": True},
        {"whole_library": True, "online_source": "metron_api"},
        {"publisher_id": 2, "series_id": 1},
        {"series_id": 1, "sync": True},
    ):
        await call("/metadata/refresh/preview", body, status=422)
    for body in (
        {"refresh_run": "a" * 32, "query": "abc"},
        {"refresh_run": "a" * 32, "reconcile_run": "b" * 32},
    ):
        await call("/metadata/synchronize/preview", body, status=422)
    await call("/metadata/refresh/" + "a" * 32, status=404)
    edit = {
        "action": "set",
        "value": "Title",
        "selection": {"source": "metron_api", "proof": "a" * 64},
    }
    await call(
        "/story-arcs/1",
        {"expected_revision": "1", "edits": {"title": edit}},
        method="PATCH",
        status=422,
    )
    async with sec_db() as db:
        assert not await db.scalar(select(UtilityJob.id))


async def test_three_distinct_approvals(access, sec_db, monkeypatch, tmp_path):
    call, mgr = access
    path, sid, iid = await library(sec_db, tmp_path, conflict=True)
    original = path.read_bytes()
    await cached_provider(sec_db, monkeypatch)
    task = await call(
        "/metadata/refresh/preview",
        {"series_id": sid, "issue_ids": [iid], "groups": ["titles"]},
        status=202,
    )
    run = task["id"]
    base = f"/metadata/refresh/{run}"
    assert task["state"] == "QUEUED"
    assert not (await call(base))["confirmation"]
    await call(base, key="other", status=404)
    await call(f"/metadata/reconcile/{run}", status=404)
    await mgr.dispatch_next()
    page = await call(base)
    assert page["job"]["state"] == "COMPLETED"
    (item,) = page["items"]
    assert item["issue_id"] == iid
    assert any(p["value"] == "Cached title" for p in item["proposals"])
    assert page["mode"] == "missing"
    token = page["confirmation"]
    assert token
    await call(base + "/apply", {"confirmation": token}, key="other", status=404)
    await call(base + "/apply", {"confirmation": token + "x"}, status=409)
    applied = await call(base + "/apply", {"confirmation": token}, status=202)
    repeat = await call(base + "/apply", {"confirmation": token}, status=202)
    assert repeat["id"] == applied["id"]
    await mgr.dispatch_next()
    async with sec_db() as db:
        issue = await db.get(Issue, iid)
        assert (issue.title, issue.description) == ("Cached title", "Saved summary")
        assert (await db.get(Series, sid)).description is None
    review = await call("/metadata/reconcile/preview", {"refresh_run": applied["id"]}, status=202)
    await mgr.dispatch_next()
    path_review = "/metadata/reconcile/" + review["id"]
    report = await call(path_review)
    (row,) = report["items"]
    chosen = f"{iid}:issue.description:ComicInfo.xml"
    assert chosen in row["choices"] and row["fields"]
    resolve = {"confirmation": report["confirmation"], "selected": [chosen]}
    await call(path_review + "/resolve", {**resolve, "confirmation": token}, status=409)
    await call(path_review + "/resolve", {**resolve, "selected": [chosen, chosen]}, status=409)
    result = await call(path_review + "/resolve", resolve)
    assert result["issue_id"] == iid
    await call(path_review + "/resolve", resolve, status=409)
    async with sec_db() as db:
        assert (await db.get(Issue, iid)).description == "File version"
    assert path.read_bytes() == original
    writing = await call(
        "/metadata/synchronize/preview", {"reconcile_run": review["id"]}, status=202
    )
    await mgr.dispatch_next()
    preview = "/metadata/synchronize/" + writing["id"]
    ready = await call(preview)
    (record,) = ready["items"]
    assert record["ready"] and record["issue_id"] == iid and record["changes"]
    approve = {"confirmation": ready["confirmation"], "issue_ids": [iid], "confirm_write": True}
    await call(preview + "/apply", approve, key="edit", status=403)
    await call(preview + "/apply", approve, key="other", status=404)
    await call(preview + "/apply", {**approve, "confirm_write": False}, status=422)
    await call(preview + "/apply", {**approve, "confirm_write": 1}, status=422)
    await call(preview + "/apply", {**approve, "confirmation": report["confirmation"]}, status=409)
    await call(preview + "/apply", {**approve, "issue_ids": [iid + 1]}, status=409)
    write = await call(preview + "/apply", approve, status=202)
    job_url = "/utilities/jobs/" + write["id"]
    assert (await call(job_url))["controls"] == ["cancel"]
    assert not (await call(job_url, key="other"))["controls"]
    writer_control = "/metadata/synchronize/" + write["id"] + "/control/preview"
    plan = await call(writer_control, {"action": "cancel"})
    assert plan["job"]["operation"] == "apply"
    await call(writer_control, {"action": "cancel"}, key="other", status=404)
    await call(writer_control, {"action": "cancel"}, key="edit", status=403)
    await call("/metadata/synchronize/" + write["id"], key="other", status=404)
    await call(
        "/metadata/synchronize/" + write["id"] + "/control",
        {"action": "resume"},
        key="edit",
        status=403,
    )
    await call(preview + "/apply", approve, status=409)
    assert path.read_bytes() == original
    await mgr.dispatch_next()
    assert (await call(preview))["items"][0]["status"] == "Written"
    assert (await call("/metadata/synchronize/" + write["id"]))["job"]["completed"] == 1
    with ZipFile(path) as archive:
        assert archive.read("page.jpg") == b"page bytes"
        for name in ("ComicInfo.xml", "MetronInfo.xml"):
            assert b"Cached title" in archive.read(name)
    assert not (path.parent / "series.json").exists()


async def test_independent_sidecar_and_xml_decisions(access, sec_db, monkeypatch, tmp_path):
    call, mgr = access
    path, sid, iid = await library(sec_db, tmp_path)
    await cached_provider(sec_db, monkeypatch)
    original = path.read_bytes()
    start = await call(
        "/metadata/refresh/preview", {"series_id": sid, "groups": ["titles"]}, status=202
    )
    await mgr.dispatch_next()
    base = "/metadata/refresh/" + start["id"]
    approval = (await call(base))["confirmation"]
    job = await call(base + "/apply", {"confirmation": approval}, status=202)
    await mgr.dispatch_next()
    run = await call("/metadata/synchronize/preview", {"refresh_run": job["id"]}, status=202)
    await mgr.dispatch_next()
    preview = "/metadata/synchronize/" + run["id"]
    data = await call(preview)
    assert {i["issue_id"] for i in data["items"]} == {None, iid}
    assert not (path.parent / "series.json").exists()
    request = {"confirmation": data["confirmation"], "confirm_write": True, "series_ids": [sid]}
    await call(preview + "/apply", {**request, "page": 2}, status=409)
    await call(preview + "/apply", request, status=202)
    await mgr.dispatch_next()
    assert path.read_bytes() == original
    assert "Cached series summary" in (path.parent / "series.json").read_text()
    assert next(row for row in (await call(preview))["items"] if row["issue_id"] == iid)["ready"]


async def test_changed_comic_is_not_overwritten_after_approval(access, sec_db, tmp_path):
    call, mgr = access
    path, _, iid = await library(sec_db, tmp_path)
    job = await call("/metadata/synchronize/preview", {"destination": "comics"}, status=202)
    await mgr.dispatch_next()
    url = "/metadata/synchronize/" + job["id"]
    page = await call(url)
    body = {"confirmation": page["confirmation"], "issue_ids": [iid], "confirm_write": True}
    writer = await call(url + "/apply", body, status=202)
    await call("/metadata/synchronize/" + writer["id"], key="other", status=404)
    with ZipFile(path, "a") as archive:
        archive.writestr("other.jpg", b"new page")
    changed = path.read_bytes()
    await mgr.dispatch_next()
    assert path.read_bytes() == changed
    assert (await call(url))["items"][0]["status"] == "Needs review"


async def test_controls_only_affect_current_keys_metadata_jobs(access, sec_db, tmp_path):
    call, mgr = access
    _, sid, _ = await library(sec_db, tmp_path)
    task = await call(
        "/metadata/refresh/preview", {"series_id": sid, "mode": "managed"}, key="edit", status=202
    )
    base = "/metadata/refresh/" + task["id"]
    preview = base + "/control/preview"
    await call(preview, {"action": "cancel"}, key="other", status=404)
    await call(preview, {"action": "rollback"}, key="edit", status=422)
    await call(preview, {"action": "resume"}, key="edit", status=409)
    plan = await call(preview, {"action": "cancel"}, key="edit")
    confirmed = {"action": "cancel", "confirmation": plan["confirmation"], "confirm": True}
    await call(base + "/control", confirmed, key="other", status=404)
    result = await call(base + "/control", confirmed, key="edit")
    assert result["state"] == "CANCELLED"
    assert not (await call(base, key="edit"))["confirmation"]
    async with sec_db.begin() as db:
        from pullbox.services.enrichment_jobs import queue_preview

        other = await queue_preview(db, mgr, sid, 1, "UI")
    await call("/metadata/refresh/" + other.id, key="edit", status=404)


async def test_structured_library_edits(access, sec_db):
    call, _ = access
    async with sec_db.begin() as db:
        profiles = await seed_cast(db)
    path = "/issues/1/metadata-editor"
    view = await call(path, key="read")
    label = "Hero, Jr."
    changes = {
        "library_revision": view["revision"],
        "edits": {
            "characters": {
                "source": "custom",
                "value": label,
                "protect": True,
                "cast": {
                    "revision": view["character_options"]["revision"],
                    "profiles": {label: profiles["Hero"]},
                },
            }
        },
    }
    await call(path, changes, key="read", method="PATCH", status=403)
    result = await call(path, changes, key="edit", method="PATCH")
    assert result["values"]["characters"] == label
    assert result["character_options"]["assigned"][label] == profiles["Hero"]
    await call(path, changes, key="edit", method="PATCH", status=409)
    await call(path, {"edits": changes["edits"]}, key="edit", method="PATCH", status=422)
    changes["library_revision"] = result["revision"]
    changes["edits"]["characters"]["selection"] = {"source": "ComicInfo.xml", "proof": "a" * 64}
    await call(path, changes, key="edit", method="PATCH", status=422)
    await call(
        path,
        {
            "library_revision": result["revision"],
            "edits": {"characters": {"source": "ComicInfo.xml", "protect": True}},
        },
        key="edit",
        method="PATCH",
        status=422,
    )


async def test_explicit_provider_values_and_verified_choice(access, sec_db, monkeypatch):
    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceRegistry

    call, _ = access
    async with sec_db.begin() as db:
        db.add(MetadataSourceConfig(source="metron_api", enabled=True, priority=1, revision=1))
    sid, iid, bundle = await seed(sec_db)
    calls = []

    async def fetch(self, source, external_id, **kwargs):
        calls.append(external_id)
        return MetadataFetch(status=SourceStatus.OK, data=bundle.issues[0])

    monkeypatch.setattr(MetadataSourceRegistry, "issue", fetch)
    base = f"/issues/{iid}"
    await call(base + "/provider-values", key="read")
    await call(base + "/provider-values", {"force": True}, key="edit", status=422)
    assert not calls
    await call(base + "/provider-values", {}, key="read", status=403)
    bundle.issues[0].title = "A provider title"
    comparison = await call(base + "/provider-values", {}, key="edit")
    assert calls
    row = next(r for r in comparison["sources"] if "title" in r["proofs"])
    value = row["values"]["title"]
    choice = {"source": row["source"], "proof": row["proofs"]["title"]}
    current = await call(base)
    assert current["title"] != "A provider title"
    body = {
        "expected_revision": current["revision"],
        "edits": {"title": {"action": "set", "value": value, "selection": choice}},
    }
    body["edits"]["title"]["value"] = "private-value"
    await call(base, body, key="edit", method="PATCH", status=422)
    body["edits"]["title"]["value"] = value
    updated = await call(base, body, key="edit", method="PATCH")
    assert updated["title"] == "A provider title"

    async def series(self, source, external_id, **kwargs):
        calls.append(external_id)
        return MetadataFetch(status=SourceStatus.OK, data=bundle.series)

    monkeypatch.setattr(MetadataSourceRegistry, "series", series)
    calls.clear()
    await call(f"/series/{sid}/provider-values", key="read")
    await call(f"/series/{sid}/provider-values", {"force": True}, key="edit", status=422)
    assert not calls
    bundle.series.description = "Updated provider summary"
    comparison = await call(f"/series/{sid}/provider-values", {}, key="edit")
    assert calls
    row = next(r for r in comparison["sources"] if "description" in r.get("proofs", {}))
    current = await call(f"/series/{sid}")
    assert current["metadata"]["description"] != "Updated provider summary"
    proposal = {
        "action": "set",
        "value": row["values"]["description"],
        "selection": {"source": row["source"], "proof": row["proofs"]["description"]},
    }
    edited = await call(
        f"/series/{sid}",
        {"expected_revision": current["revision"], "edits": {"description": proposal}},
        key="edit",
        method="PATCH",
    )
    assert edited["metadata"]["description"] == "Updated provider summary"
