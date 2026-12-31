"""Subjects use the same saved issue labels in detail, navigation and exports."""

from sqlalchemy import update

from pullbox.core.metadata_identity import MetadataSource
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.services.issue_library_editor import read_issue_library, save_issue_library
from pullbox.utilities.export_catalog import export_records
from tests.integration.metadata_identity.test_issue_content_rating import review
from tests.integration.metadata_identity.test_series_refresh import seed
from tests.integration.metadata_identity.test_subject_registry import picked

pytest_plugins = ["conftest_security"]


async def test_subject_navigation_requires_a_current_saved_relationship(
    authenticated_client, sec_db
):
    client = authenticated_client
    async with sec_db.begin() as db:
        for priority, source in enumerate(MetadataSource):
            db.add(
                MetadataSourceConfig(
                    source=source.value, enabled=True, priority=priority, revision=1
                )
            )
    _, iid, data = await seed(sec_db, count=2)
    profile = data.issues[0]
    profile.list_choices = {"locations": ("Denver, Colorado",)}
    profile.resource_ids = {"locations": ("12",)}
    async with sec_db.begin() as db:
        view = await read_issue_library(db, iid)
        await save_issue_library(db, iid, review(view, locations=picked(profile, iid, "locations")))
    roster = f"/api/v1/issues/{iid}/subjects"
    (entry,) = (await client.get(roster)).json()
    assert entry["name"] == "Denver, Colorado" and not entry["stale"]
    pid = entry["profile_id"]
    path = f"/api/v1/subjects/{pid}/issues"
    modal = f"/htmx/subjects/{pid}/issues"
    origin = f"{modal}?issue_id={iid}"
    details = f"/htmx/issues/{iid}/metadata"
    assert origin in (await client.get(details)).text
    assert origin in (await client.get(f"/issues/{iid}")).text
    response = await client.get(origin)
    assert "Location: Denver, Colorado" in response.text
    assert "no-store" in response.headers["cache-control"]
    assert (await client.get(f"{modal}?issue_id={iid + 1}")).status_code == 404
    assert (await client.get(path + "?limit=0")).status_code == 422
    assert (await client.get(roster.replace(f"/{iid}/", "/99999/"))).status_code == 404
    page = (await client.get(path)).json()
    assert page["total"] == 1 and page["items"][0]["saved_names"] == [entry["name"]]
    async with sec_db.begin() as db:
        exported = await export_records(db, ["location_profiles"], "owned")
        assert exported == [{"location_profiles": [{"name": entry["name"], "profile_id": pid}]}]
        await db.execute(update(IssueExternalIdentity).values(verification_state="stale"))
    assert (await client.get(path)).status_code == 404
    assert (await client.get(origin)).status_code == 404
    (lost,) = (await client.get(roster)).json()
    assert lost["name"] == entry["name"] and lost["stale"] and not lost["profile_id"]
    body = (await client.get(details)).text
    assert modal not in body and entry["name"] in body
