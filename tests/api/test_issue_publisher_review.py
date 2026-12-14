"""A cover brand is not a publisher alias or a transferable Metron ID."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring

from pullbox.api.v1 import issue_metadata_links as api
from pullbox.models import LibraryFile, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.publisher import Publisher
from pullbox.services.issue_file_metadata import prepare_file_metadata
from pullbox.utilities.executors.file_metadata import FileMetadataExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobType
from tests.api.test_gcd_local import activate, gcd_dump
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_metadata_sources_api import csrf
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared

pytest_plugins = ["conftest_security"]


@pytest.mark.parametrize(
    "case",
    [
        "imprint",
        "no_imprint",
        "both_skybound",
        "other_parent",
        "other_issue",
        "inactive",
        "stale",
        "comicinfo",
        "keep",
        "unlinked",
        "no_brand",
        "misleading_label",
    ],
)
async def test_confirm_publisher_id_removal(
    case, authenticated_client, sec_db, tmp_path, monkeypatch
):
    client = authenticated_client
    manager = JobQueueManager(sec_db)
    manager.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
    monkeypatch.setattr(api, "_get_manager", lambda: manager)
    monkeypatch.setattr(api, "_schedule_dispatch", lambda manager: None)
    catalog = gcd_dump(tmp_path / "brands.db")
    with closing(sqlite3.connect(catalog)) as db, db:
        db.executescript("""
            UPDATE gcd_publisher SET name='Image';
            CREATE TABLE gcd_brand(id INTEGER PRIMARY KEY, name TEXT, deleted INTEGER);
            CREATE TABLE gcd_issue_brand_emblem(
                id INTEGER PRIMARY KEY, issue_id INTEGER, brand_id INTEGER);
            CREATE TABLE gcd_brand_emblem_group(
                id INTEGER PRIMARY KEY, brand_id INTEGER, brandgroup_id INTEGER);
            CREATE TABLE gcd_brand_group(
                id INTEGER PRIMARY KEY, name TEXT, parent_id INTEGER, deleted INTEGER);
            INSERT INTO gcd_brand VALUES (12506,'[Skybound flying figure]',0), (187,'Image',0);
            INSERT INTO gcd_issue_brand_emblem VALUES (1,12,12506),(2,12,187);
            INSERT INTO gcd_brand_emblem_group VALUES (1,12506,2650);
            INSERT INTO gcd_brand_group VALUES (2650,'Skybound',1,0);
        """)
        if case == "other_parent":
            db.execute("UPDATE gcd_brand_group SET parent_id=2")
        if case == "other_issue":
            db.execute("UPDATE gcd_issue_brand_emblem SET issue_id=10")
        if case == "no_brand":
            db.execute("ALTER TABLE gcd_issue ADD COLUMN no_brand INTEGER DEFAULT 1")
        if case == "misleading_label":
            db.execute("UPDATE gcd_brand_group SET name='Another brand'")
    if case != "inactive":
        activated = await activate(client, catalog)
        assert activated.status_code == 200, activated.text
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        old = "Skybound" if case == "both_skybound" else "Image"
        imprint = "<Imprint>Skybound</Imprint>" if case == "imprint" else ""
        with ZipFile(staged.path) as original, ZipFile(path, "w") as output:
            output.writestr("page.jpg", original.read("page.jpg"))
            output.writestr(
                "ComicInfo.xml",
                original.read("ComicInfo.xml").replace(
                    b"</ComicInfo>", f"<Publisher>{old}</Publisher>{imprint}</ComicInfo>".encode()
                ),
            )
            output.writestr(
                "MetronInfo.xml",
                original.read("MetronInfo.xml").replace(
                    b"</Series>", b'</Series><Publisher id="18"><Name>Skybound</Name></Publisher>'
                ),
            )
        async with sec_db.begin() as session:
            parent = Publisher(name="Image")
            session.add(parent)
            await session.flush()
            (await session.get(Series, sid)).publisher_id = parent.id
            links = dict(
                identity_namespace="gcd",
                verification_state="verified",
                evidence_kind="provider_result",
            )
            session.add(SeriesExternalIdentity(series_id=sid, external_id="2999", **links))
            if case != "unlinked":
                session.add(IssueExternalIdentity(issue_id=iid, external_id="12", **links))
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        before = path.read_bytes()
        async with sec_db() as session:
            automatic = await prepare_file_metadata(session, iid, automatic_pair=True)
            assert not automatic.preview.ready
        endpoint = f"/api/v1/issues/{iid}/metadata-editor"
        headers = csrf(client)
        revision = (await client.get(endpoint + "/library")).json()["revision"]
        draft = {"library_revision": revision, "edits": {}}
        first = await client.post(endpoint + "/preview", json=draft, headers=headers)
        assert first.status_code == 200, first.text
        row = next(c for c in first.json()["conflicts"] if c["key"] == "series.publisher")
        source = {"comicinfo": "ComicInfo.xml", "keep": "MetronInfo.xml"}.get(case, "library")
        draft.update(
            file_revision=first.json()["editor_file_revision"],
            sync_file=True,
            series_choices={"series.publisher": source},
        )
        result = await client.post(endpoint + "/preview", json=draft, headers=headers)
        if case in {
            "other_parent",
            "other_issue",
            "inactive",
            "unlinked",
            "no_brand",
            "misleading_label",
        }:
            assert not row["options"][0]["selectable"]
            assert result.status_code == 409
            assert "publisher ID" in result.json()["detail"]
            assert path.read_bytes() == before
            return
        assert result.status_code == 200, result.text
        assert "Skybound" in row["note"] and "Image" in row["note"] and "GCD" in row["note"]
        report = result.json()
        assert report["ready"] and not report["editor_direct_save"]
        if case == "keep":
            assert "publisher_id_removal" not in report
            accepted = await client.post(
                endpoint + "/write",
                json={**draft, "review_key": report["review_key"]},
                headers=headers,
            )
            assert accepted.status_code == 202
            await manager.dispatch_next()
            with ZipFile(path) as output:
                ci = fromstring(output.read("ComicInfo.xml"))
                mi = fromstring(output.read("MetronInfo.xml"))
                assert ci.findtext("Publisher") == mi.findtext("Publisher/Name") == "Skybound"
                assert mi.find("Publisher").get("id") == "18"
            return
        assert report["publisher_id_removal"] == {
            "id": "18",
            "brand": "Skybound",
            "publisher": "Image",
        }
        assert any(
            c["field"] == "MetronInfo/Publisher[1]/@id" and c["before"] == "18" and not c["after"]
            for c in report["changes"]
        )
        approval = {**draft, "review_key": report["review_key"]}
        for invalid in (
            {},
            {"confirmed_publisher_id": "4"},
            {"confirmed_publisher_id": "18", "review_key": "0" * 64},
        ):
            refused = await client.post(
                endpoint + "/write", json={**approval, **invalid}, headers=headers
            )
            assert refused.status_code == 409
        assert path.read_bytes() == before
        approval["confirmed_publisher_id"] = "18"
        accepted = await client.post(endpoint + "/write", json=approval, headers=headers)
        assert accepted.status_code == 202, accepted.text
        if case == "stale":
            catalog.touch()
        await manager.dispatch_next()
        if case == "stale":
            assert path.read_bytes() == before
            return
        with ZipFile(path) as output:
            ci = fromstring(output.read("ComicInfo.xml"))
            mi = fromstring(output.read("MetronInfo.xml"))
            assert ci.findtext("Publisher") == mi.findtext("Publisher/Name") == "Image"
            assert mi.find("Publisher").get("id") is None
            assert (
                ci.findtext("Imprint")
                == mi.findtext("Publisher/Imprint")
                == ("Skybound" if imprint else None)
            )
            assert output.read("page.jpg") == b"page bytes"
        async with sec_db() as session:
            after = await prepare_file_metadata(session, iid, automatic_pair=True)
            assert not after.preview.conflicts
            assert after.target.binding.metadata.series.values.publisher == "Image"
