"""Single-issue editing reuses the guarded pair writer without touching siblings."""

from datetime import UTC, datetime
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.models import Issue, LibraryFile
from pullbox.models.creator import Creator, IssueCreator
from pullbox.models.library import LibraryFileStorageMode
from pullbox.models.metadata_baseline import IssueMetadataBaseline
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.utilities.executors.file_metadata import FileMetadataExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobType
from tests.api.test_issue_archive_metadata import sec_db as _sec_db
from tests.api.test_metadata_sources_api import csrf
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_metadata_editor import edit
from tests.integration.metadata_identity.test_issue_tag_editor import source

pytest_plugins = ["conftest_security"]
sec_db = _sec_db


@pytest.mark.parametrize("action", ["append", "append_file", "change_role", "change_file_role"])
async def test_edit_does_not_merge_people_with_the_same_name(
    authenticated_client, sec_db, tmp_path, action
):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        async with sec_db.begin() as session:
            for cv_id, role in [(101, "Writer"), (202, "inker")]:
                person = Creator(name="Sam Doe", comicvine_id=cv_id)
                session.add(person)
                await session.flush()
                session.add(IssueCreator(issue_id=iid, creator_id=person.id, role=role))
        before = path.read_bytes(), path.stat().st_mtime_ns
        url = f"/api/v1/issues/{iid}/metadata-editor"
        client = authenticated_client
        current = (await client.get(url + "/library")).json()
        credits = current["values"]["credits"]
        assert credits == "Sam Doe | inker, writer"
        appending = action.startswith("append")
        if not appending:
            credits = "Sam Doe | writer"
        credit_edit = {"source": "custom", "value": credits + "\nRae Doe | editor"}
        body = {
            "library_revision": current["revision"],
            "edits": {
                "credits": {**credit_edit, "protect": False},
                "title": {"source": "custom", "value": "Changed", "protect": False},
            },
        }
        if action == "append_file":
            assert await edit(sec_db, iid, {"credits": credit_edit}) == "written"
            with ZipFile(path) as archive:
                xml = ET.fromstring(archive.read("ComicInfo.xml"))
                assert xml.findtext("Inker") == xml.findtext("Writer") == "Sam Doe"
                assert xml.findtext("Editor") == "Rae Doe"
        else:
            if action == "change_file_role":
                response = await client.post(url + "/preview", json=body, headers=csrf(client))
            else:
                response = await client.patch(url + "/library", json=body, headers=csrf(client))
            if appending:
                assert response.status_code == 200, response.text
            else:
                assert response.status_code == 409 and "same name" in response.text, response.text
                assert (await client.get(url + "/library")).json() == current
            assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        async with sec_db() as session:
            rows = (
                await session.execute(
                    select(Creator.comicvine_id, IssueCreator.role)
                    .join_from(IssueCreator, Creator)
                    .where(IssueCreator.issue_id == iid)
                )
            ).all()
            expected = {(101, "Writer"), (202, "inker")}
            if appending:
                expected.add((None, "editor"))
            assert set(rows) == expected


async def test_primary_comicinfo_needs_no_duplicate_review_and_preserves_nested_copy(
    authenticated_client, sec_db, tmp_path, monkeypatch
):
    import pullbox.api.v1.issue_metadata_links as api
    from tests.integration.metadata_identity.test_issue_comicinfo_copies import ROOT, copies

    manager = JobQueueManager(sec_db)
    manager.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
    monkeypatch.setattr(api, "_get_manager", lambda: manager)
    monkeypatch.setattr(api, "_schedule_dispatch", lambda manager: None)
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        await copies(sec_db, plan, path, ROOT)
        original = path.read_bytes()
        iid = plan.target.binding.metadata.issues[0].local_id
        client = authenticated_client
        url = f"/api/v1/issues/{iid}/metadata-editor"
        revision = (await client.get(url + "/library")).json()["revision"]
        body = {"edits": {}, "library_revision": revision}
        headers = csrf(client)
        first = await client.post(url + "/preview", json=body, headers=headers)
        assert first.status_code == 200, first.text
        assert "comicinfo_copies" not in first.json()
        body.update(sync_file=True, file_revision=first.json()["editor_file_revision"])
        preview = await client.post(url + "/preview", json=body, headers=headers)
        assert preview.status_code == 200 and preview.json()["ready"]
        approval = dict(body, review_key=preview.json()["review_key"])
        queued = await client.post(url + "/write", json=approval, headers=headers)
        assert queued.status_code == 202, queued.text
        assert path.read_bytes() == original
        await manager.dispatch_next()
        report = await client.get(f"/api/v1/issues/{iid}/file-metadata/job")
        assert report.json()["job"]["state"] == "COMPLETED", report.text
        with ZipFile(path) as archive:
            assert archive.read("pages/ComicInfo.xml") == f"<ComicInfo>{ROOT}</ComicInfo>".encode()
            assert ET.fromstring(archive.read("ComicInfo.xml")).findtext("Notes") == "Library note"
            assert archive.read("MetronInfo.xml")
        reopened = await client.post(
            url + "/preview",
            json={
                "edits": {},
                "library_revision": (await client.get(url + "/library")).json()["revision"],
            },
            headers=headers,
        )
        assert reopened.status_code == 200 and "comicinfo_copies" not in reopened.json()


async def test_cover_colorist_survives_paired_save_and_reopen(
    authenticated_client, sec_db, tmp_path
):
    from pullbox.services.metadata_credits import read_issue_credits

    async with prepared(sec_db, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        credits = "Interior | colorist\nJacket | cover colorist"
        changes = {"credits": {"source": "custom", "value": credits}}
        assert await edit(sec_db, iid, changes) == "written"
        with ZipFile(path) as archive:
            ci = ET.fromstring(archive.read("ComicInfo.xml"))
            assert ci.findtext("Colorist") == "Interior"
            assert ci.findtext("CoverArtist") == "Jacket"
            mi = ET.fromstring(archive.read("MetronInfo.xml"))
            assert {
                c.findtext("Creator"): c.findtext("Roles/Role")
                for c in mi.findall("Credits/Credit")
            } == {"Interior": "Colorist", "Jacket": "Cover"}
        url = f"/api/v1/issues/{iid}/metadata-editor"
        library = (await authenticated_client.get(url + "/library")).json()
        assert library["values"]["credits"] == credits
        response = await authenticated_client.post(
            url + "/preview",
            json={"edits": {}, "library_revision": library["revision"]},
            headers=csrf(authenticated_client),
        )
        assert response.status_code == 200, response.text
        preview = response.json()
        assert not preview["conflicts"] and not preview["changes"]
        field = next(f for f in preview["editor_fields"] if f["key"] == "issue.credits")
        assert not field["differs"] and field["current"] == credits
        assert (
            await edit(sec_db, iid, {"description": {"source": "custom", "value": "New"}})
            == "written"
        )
        async with sec_db() as session:
            stored = (await read_issue_credits(session, [iid]))[iid]
            assert [(c.name, c.role) for c in stored] == [
                ("Interior", "colorist"),
                ("Jacket", "cover colorist"),
            ]


async def test_library_only_creator_roles_survive_preview_sync_and_reopen(
    authenticated_client, sec_db, tmp_path
):
    from pullbox.schemas.metadata_credits import MetadataCredit
    from pullbox.services.metadata_credits import read_issue_credits, write_issue_credits

    async with prepared(sec_db, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        stored = (
            MetadataCredit(name="Creator", role="art director, writer"),
            MetadataCredit(name="Director", role="art director"),
        )
        async with sec_db.begin() as session:
            await write_issue_credits(session, {issue: stored})
        before = path.read_bytes(), path.stat().st_mtime_ns
        base = f"/api/v1/issues/{issue}/metadata-editor"
        headers = csrf(authenticated_client)

        async def preview(edits):
            response = await authenticated_client.post(
                base + "/preview", json={"edits": edits}, headers=headers
            )
            assert response.status_code == 200, response.text
            review = response.json()
            assert review["ready"] and not review["conflicts"]
            field = next(f for f in review["editor_fields"] if f["key"] == "issue.credits")
            assert field["editable"] and not field["differs"]
            assert field["current"] == "Creator | art director, writer\nDirector | art director"
            return review

        changes = {"description": {"source": "custom", "value": "Reviewed summary"}}
        await preview({})
        assert (await preview(changes))["changes"]
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        assert (
            await authenticated_client.get(f"/api/v1/issues/{issue}/file-metadata/job")
        ).json() == {"job": None}

        assert await edit(sec_db, issue, changes) == "written"
        with ZipFile(path) as archive:
            ci = ET.fromstring(archive.read("ComicInfo.xml"))
            assert ci.findtext("Summary") == "Reviewed summary"
            assert ci.findtext("Writer") == "Creator"
            assert "Director" not in set(ci.itertext())
            mi = ET.fromstring(archive.read("MetronInfo.xml"))
            assert [
                (c.findtext("Creator"), [role.text for role in c.findall("Roles/Role")])
                for c in mi.findall("Credits/Credit")
            ] == [("Creator", ["Writer"]), ("Director", [])]
        async with sec_db() as session:
            assert (await read_issue_credits(session, [issue]))[issue] == stored
        assert not (await preview({}))["changes"]


async def test_editor_adds_a_credit_beside_an_identified_creator(
    authenticated_client, sec_db, tmp_path
):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(
            sec_db,
            plan,
            path,
            "",
            "",
            ci_extra="<Writer>Original Writer</Writer>",
            mi_extra='<Credits><Credit><Creator id="c-1">Original Writer</Creator>'
            '<Roles><Role id="r-2">Writer</Role></Roles></Credit></Credits>',
        )
        before = path.read_bytes(), path.stat().st_mtime_ns
        refused = await authenticated_client.post(
            f"/api/v1/issues/{issue}/metadata-editor/preview",
            json={"edits": {"credits": {"source": "custom", "value": "A Translator | Translator"}}},
            headers=csrf(authenticated_client),
        )
        assert (
            refused.status_code == 409 and "keep the existing MetronInfo.xml names" in refused.text
        )
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        edits = {
            "credits": {
                "source": "custom",
                "value": "Original Writer | Writer\nA Translator | Translator",
            }
        }
        response = await authenticated_client.post(
            f"/api/v1/issues/{issue}/metadata-editor/preview",
            json={"edits": edits},
            headers=csrf(authenticated_client),
        )
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        assert response.status_code == 200, response.text
        assert response.json()["ready"], response.text
        assert await edit(sec_db, issue, edits) == "written"
        with ZipFile(path) as archive:
            ci = ET.fromstring(archive.read("ComicInfo.xml"))
            mi = ET.fromstring(archive.read("MetronInfo.xml"))
            assert archive.read("page.jpg") == b"page bytes"
        assert (ci.findtext("Writer"), ci.findtext("Translator")) == (
            "Original Writer",
            "A Translator",
        )
        assert [
            (
                c.findtext("Creator"),
                c.find("Creator").attrib,
                c.findtext("Roles/Role"),
                c.find("Roles/Role").attrib,
            )
            for c in mi.findall("Credits/Credit")
        ] == [
            ("Original Writer", {"id": "c-1"}, "Writer", {"id": "r-2"}),
            ("A Translator", {}, "Translator", {}),
        ]


async def test_editor_exposes_clean_empty_and_protected_fields_without_writing(
    authenticated_client, sec_db, tmp_path
):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        issue_id = plan.target.binding.metadata.issues[0].local_id
        before = path.read_bytes(), path.stat()
        response = await authenticated_client.post(
            f"/api/v1/issues/{issue_id}/metadata-editor/preview",
            json={},
            headers=csrf(authenticated_client),
        )
        assert response.status_code == 200, response.text
        fields = {item["key"]: item for item in response.json()["editor_fields"]}
        assert fields["issue.title"]["editable"]
        assert fields["issue.description"]["current"] == ""
        assert not fields["issue.issue_number_text"]["editable"]
        assert not fields["series.title"]["editable"]
        for key in ("xml.Pages", "xml.LastModified", "xml.ResourceIDs"):
            assert not fields[key]["editable"] and not fields[key]["current"]
        assert fields["issue.age_rating"]["editable"]
        assert not response.json()["editor_changed"]
        assert (path.read_bytes(), path.stat()) == before


@pytest.mark.parametrize(
    "long_fraction", [False, True], ids=["annotated-timestamp", "long-timestamp"]
)
async def test_protected_archive_inventory_survives_an_unrelated_edit(
    authenticated_client, sec_db, tmp_path, long_fraction
):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        stamp = "2026-09-01T22:12:30" + ("." + "1" * 100 if long_fraction else "") + "-07:00"
        annotated = stamp.replace("T", "<!--private-annotation-->T")
        await source(
            sec_db,
            plan,
            path,
            "Noir",
            '<Tag id="private-resource-id">Noir</Tag>',
            ci_extra='<Pages><Page Image="0" Bookmark="private-note" Key="private-key"/></Pages>',
            mi_extra=f"<LastModified>{annotated}</LastModified>",
        )
        before = path.read_bytes()
        response = await authenticated_client.post(
            f"/api/v1/issues/{issue}/metadata-editor/preview",
            json={},
            headers=csrf(authenticated_client),
        )
        assert response.status_code == 200, response.text
        report = response.json()
        fields = {row["key"]: row for row in report["editor_fields"]}
        for key, value in (
            ("xml.Pages", "1 page entry"),
            (
                "xml.LastModified",
                "Timestamp recorded (too long to display)" if long_fraction else stamp,
            ),
            ("xml.ResourceIDs", "1 entry with an ID"),
        ):
            row = fields[key]
            assert row["current"] == row["proposed"] == value
            assert not any(row[k] for k in ("differs", "editable", "selected", "options"))
            assert "private-" not in str(row)
        assert report["ready"] and not report["editor_changed"] and path.read_bytes() == before
        assert (
            await edit(sec_db, issue, {"review": {"source": "custom", "value": "Good read"}})
            == "written"
        )
        with ZipFile(path) as archive:
            ci = ET.fromstring(archive.read("ComicInfo.xml"))
            mi = ET.fromstring(archive.read("MetronInfo.xml"))
            assert ci.find("Pages/Page").attrib == {
                "Image": "0",
                "Bookmark": "private-note",
                "Key": "private-key",
            }
            assert mi.findtext("LastModified") == stamp
            assert annotated.encode() in archive.read("MetronInfo.xml")
            assert mi.find("Tags/Tag").get("id") == "private-resource-id"
            assert mi.find("Series").get("id") == "12" and mi.findtext("IDS/ID") == "42"
            assert (
                ci.findtext("Review") == "Good read" and archive.read("page.jpg") == b"page bytes"
            )


async def test_preview_accepts_all_editable_fields_together(authenticated_client, sec_db, tmp_path):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        issue_id = plan.target.binding.metadata.issues[0].local_id
        endpoint = f"/api/v1/issues/{issue_id}/metadata-editor/preview"
        headers = csrf(authenticated_client)
        before = path.read_bytes()
        initial = await authenticated_client.post(endpoint, json={}, headers=headers)
        assert initial.status_code == 200
        keys = {
            f["key"].removeprefix("issue.")
            for f in initial.json()["editor_fields"]
            if f["editable"]
        }
        assert {"genres", "tags", "characters", "teams", "locations"} <= keys
        # Every library value in this fixture is empty: keeping it would be a no-op.
        edits = {key: {"source": "clear"} for key in keys}
        report = await authenticated_client.post(endpoint, json={"edits": edits}, headers=headers)
        assert report.status_code == 200, report.text
        assert {
            f["key"].removeprefix("issue.") for f in report.json()["editor_fields"] if f["selected"]
        } == keys
        assert path.read_bytes() == before


async def test_blank_keep_only_does_not_queue_a_write(authenticated_client, sec_db, tmp_path):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        issue_id = plan.target.binding.metadata.issues[0].local_id
        endpoint = f"/api/v1/issues/{issue_id}/metadata-editor"
        before = path.read_bytes(), path.stat().st_mtime_ns
        headers = csrf(authenticated_client)
        body = {"edits": {"description": {"source": "library"}}}
        preview = await authenticated_client.post(endpoint + "/preview", json=body, headers=headers)
        assert preview.status_code == 200 and not preview.json()["editor_changed"]
        result = await authenticated_client.post(
            endpoint + "/write",
            json={**body, "review_key": preview.json()["review_key"]},
            headers=headers,
        )
        assert result.status_code == 409
        job = await authenticated_client.get(f"/api/v1/issues/{issue_id}/file-metadata/job")
        assert job.status_code == 200 and job.json()["job"] is None
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before


@pytest.mark.parametrize("protect", [None, False, True], ids=["legacy", "unlocked", "locked"])
async def test_editor_custom_title_writes_both_xml_and_persists_override(
    authenticated_client, sec_db, tmp_path, monkeypatch, protect
):
    import pullbox.api.v1.issue_metadata_links as api

    manager = JobQueueManager(sec_db)
    manager.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
    monkeypatch.setattr(api, "_get_manager", lambda: manager)
    monkeypatch.setattr(api, "_schedule_dispatch", lambda manager: None)
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        issue_id = plan.target.binding.metadata.issues[0].local_id
        async with sec_db.begin() as session:
            issue = await session.get(Issue, issue_id)
            issue.description = "Keep this unselected summary."
        endpoint = f"/api/v1/issues/{issue_id}/metadata-editor"
        body = {"edits": {"title": {"source": "custom", "value": "Planet Atmos correction"}}}
        if protect is not None:
            current = await authenticated_client.get(endpoint + "/library")
            assert current.status_code == 200, current.text
            body["library_revision"] = current.json()["revision"]
            body["edits"]["title"]["protect"] = protect
            rejected = await authenticated_client.post(
                endpoint + "/preview",
                json={**body, "library_revision": "0" * 64},
                headers=csrf(authenticated_client),
            )
            assert rejected.status_code == 409 and "Reopen the editor" in rejected.text
        before = path.read_bytes()
        preview = await authenticated_client.post(
            endpoint + "/preview", json=body, headers=csrf(authenticated_client)
        )
        assert preview.status_code == 200, preview.text
        assert preview.json()["editor_changed"]
        assert path.read_bytes() == before
        response = await authenticated_client.post(
            endpoint + "/write",
            json={**body, "review_key": preview.json()["review_key"]},
            headers=csrf(authenticated_client),
        )
        assert response.status_code == 202, response.text
        assert path.read_bytes() == before
        await manager.dispatch_next()
        report = await authenticated_client.get(f"/api/v1/issues/{issue_id}/file-metadata/job")
        assert report.json()["job"]["state"] == "COMPLETED", report.text
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            assert ET.fromstring(archive.read("ComicInfo.xml")).findtext("Title") == (
                "Planet Atmos correction"
            )
            assert ET.fromstring(archive.read("MetronInfo.xml")).findtext("Stories/Story") == (
                "Planet Atmos correction"
            )
        async with sec_db() as session:
            issue = await session.get(Issue, issue_id)
            assert issue.title == "Planet Atmos correction"
            assert issue.description == "Keep this unselected summary."
            assert issue.issue_number_text == "50-X"
            baseline = await session.scalar(
                select(IssueMetadataBaseline).where(IssueMetadataBaseline.issue_id == issue_id)
            )
            snapshot = MetadataSnapshot.model_validate_json(baseline.snapshot_json)
            origin = next(o for o in snapshot.origins if o.field == "title")
            assert origin.user_override is (protect is not False)
            assert origin.provider_managed is (protect is False)


async def test_issue_editor_preserves_shared_series_and_consistent_embedded_format(
    authenticated_client, sec_db, tmp_path, monkeypatch
):
    import pullbox.api.v1.issue_metadata_links as api
    from pullbox.models.metadata_baseline import SeriesMetadataBaseline

    manager = JobQueueManager(sec_db)
    manager.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
    monkeypatch.setattr(api, "_get_manager", lambda manager=manager: manager)
    monkeypatch.setattr(api, "_schedule_dispatch", lambda manager: None)
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        series = plan.target.binding.metadata.series.local_id
        await source(
            factory=sec_db,
            plan=plan,
            path=path,
            ci_tags="",
            mi_tags="",
            ci_extra="<Format>Limited Series</Format><Summary>Old</Summary>",
        )
        before = path.read_bytes()
        sidecar = path.with_name("series.json")
        sidecar.write_bytes(b'{"name":"Unchanged"}')
        client = authenticated_client
        endpoint = f"/api/v1/issues/{issue}/metadata-editor"
        headers = csrf(client)
        revision = (await client.get(endpoint + "/library")).json()["revision"]
        body = {
            "library_revision": revision,
            "edits": {
                "genres": {"source": "custom", "value": "Historical\nThriller", "protect": False},
                "description": {"source": "ComicInfo.xml"},
            },
        }
        first = await client.post(endpoint + "/preview", json=body, headers=headers)
        assert first.status_code == 200, first.text
        assert [c["key"] for c in first.json()["conflicts"]] == ["series.series_type"]
        body.update(
            file_revision=first.json()["editor_file_revision"],
            series_choices={"series.series_type": "ComicInfo.xml"},
        )
        body["edits"]["age_rating"] = {"source": "custom", "value": "Teen"}
        mixed = {
            **body,
            "edits": {
                **body["edits"],
                "content_rating": {"source": "custom", "value": "Teen", "protect": False},
            },
        }
        assert (
            await client.post(endpoint + "/preview", json=mixed, headers=headers)
        ).status_code == 422
        response = await client.post(endpoint + "/preview", json=body, headers=headers)
        assert response.status_code == 200, response.text
        preview = response.json()
        assert preview["ready"] and not preview["editor_direct_save"]
        assert preview["conflicts"][0]["selected"] == "ComicInfo.xml"
        approved = {**body, "review_key": preview["review_key"]}
        tampered = await client.post(
            endpoint + "/write", json={**approved, "update_series": True}, headers=headers
        )
        assert tampered.status_code == 422
        for changed in (
            {"file_revision": "0" * 64},
            {"series_choices": {"issue.title": "library"}},
            {"series_choices": {"series.issue_count": "ComicInfo.xml"}},
        ):
            rejected = await client.post(
                endpoint + "/preview", json={**body, **changed}, headers=headers
            )
            assert rejected.status_code in (409, 422)
        assert path.read_bytes() == before
        submitted = await client.post(endpoint + "/write", json=approved, headers=headers)
        assert submitted.status_code == 202, submitted.text
        await manager.dispatch_next()
        saved = (await client.get(endpoint + "/library")).json()
        assert saved["values"]["genres"] == "Historical\nThriller"
        assert saved["values"]["description"] == "Old"
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            assert (
                ET.fromstring(archive.read("ComicInfo.xml")).findtext("Format") == "Limited Series"
            )
            assert (
                ET.fromstring(archive.read("MetronInfo.xml")).findtext("Series/Format")
                == "Limited Series"
            )
            assert ET.fromstring(archive.read("ComicInfo.xml")).findtext("AgeRating") == "Teen"
        async with sec_db() as session:
            baseline = await session.scalar(
                select(SeriesMetadataBaseline).where(SeriesMetadataBaseline.series_id == series)
            )
            assert baseline is None
        previous = (path.stat().st_mtime_ns, path.read_bytes())
        later = {"library_revision": saved["revision"], "edits": {}}
        opened = (await client.post(endpoint + "/preview", json=later, headers=headers)).json()
        assert "series.series_type" not in [c["key"] for c in opened["conflicts"]]
        assert opened["unchanged"] and opened["ready"]
        assert (path.stat().st_mtime_ns, path.read_bytes()) == previous
        assert sidecar.read_bytes() == b'{"name":"Unchanged"}'


async def test_editor_can_sync_without_a_fabricated_edit(
    authenticated_client, sec_db, tmp_path, monkeypatch
):
    import pullbox.api.v1.issue_metadata_links as api

    manager = JobQueueManager(sec_db)
    manager.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
    monkeypatch.setattr(api, "_get_manager", lambda: manager)
    monkeypatch.setattr(api, "_schedule_dispatch", lambda manager: None)
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        endpoint = f"/api/v1/issues/{issue}/metadata-editor"
        client = authenticated_client
        headers = csrf(client)
        body = {
            "library_revision": (await client.get(endpoint + "/library")).json()["revision"],
            "edits": {},
        }
        opened = (await client.post(endpoint + "/preview", json=body, headers=headers)).json()
        assert not opened["editor_changed"]
        body.update(file_revision=opened["editor_file_revision"], sync_file=True)
        response = await client.post(endpoint + "/preview", json=body, headers=headers)
        assert response.status_code == 200, response.text
        preview = response.json()
        assert preview["ready"] and preview["editor_changed"] and not preview["editor_direct_save"]
        response = await client.post(
            endpoint + "/write", json={**body, "review_key": preview["review_key"]}, headers=headers
        )
        assert response.status_code == 202, response.text
        await manager.dispatch_next()
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            assert "MetronInfo.xml" in archive.namelist()


async def test_shared_editor_direct_save_is_limited_to_requested_changes(
    authenticated_client, sec_db, tmp_path, monkeypatch
):
    import pullbox.api.v1.issue_metadata_links as api

    manager = JobQueueManager(sec_db)
    manager.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
    monkeypatch.setattr(api, "_get_manager", lambda: manager)
    monkeypatch.setattr(api, "_schedule_dispatch", lambda manager: None)
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        issue_id = plan.target.binding.metadata.issues[0].local_id
        endpoint = f"/api/v1/issues/{issue_id}/metadata-editor"
        client = authenticated_client
        headers = csrf(client)

        async def preview(edits):
            revision = (await client.get(endpoint + "/library")).json()["revision"]
            body = {"library_revision": revision, "edits": edits}
            response = await client.post(endpoint + "/preview", json=body, headers=headers)
            assert response.status_code == 200, response.text
            return body, response.json()

        title = {"source": "custom", "value": "Initial title", "protect": False}
        body, first = await preview({"title": title})
        assert first["ready"] and not first["editor_direct_save"]  # Adds XML documents.
        submitted = await client.post(
            endpoint + "/write", json={**body, "review_key": first["review_key"]}, headers=headers
        )
        assert submitted.status_code == 202, submitted.text
        await manager.dispatch_next()
        before = path.read_bytes()
        _, opened = await preview({})
        assert opened["ready"] and not opened["editor_direct_save"]
        assert opened["editor_file_revision"] != first["editor_file_revision"]
        edits = {
            "title": {**title, "value": "Updated title"},
            "description": {**title, "value": "New summary"},
            "cover_date": {**title, "value": "2006-05-01"},
            "store_date": {**title, "value": "2006-04-12"},
            "page_count": {**title, "value": "32"},
            "credits": {**title, "value": "New Writer | Writer"},
            "tags": {**title, "value": "Signed\nNoir"},
            "genres": {**title, "value": "Noir\nMystery"},
            "isbn": {**title, "value": "0-306-40615-2"},
            "upc": {**title, "value": "036000291452 00111"},
            "gtin": {**title, "value": "036000291452"},
            "prices": {**title, "value": "US 3.99 USD\nCA 4.99 CAD"},
        }
        body, clean = await preview(edits)
        assert clean["editor_file_revision"] == opened["editor_file_revision"]
        assert clean["review_key"] != opened["review_key"]
        assert clean["ready"] and clean["editor_direct_save"], clean["changes"]
        async with sec_db.begin() as session:
            issue = await session.get(Issue, issue_id)
            issue.description = "An unrelated library change not yet in either file."
        _, extra = await preview({"title": edits["title"]})
        assert any("Summary" in change["field"] for change in extra["changes"])
        assert extra["ready"] and not extra["editor_direct_save"]
        stale = await client.post(
            endpoint + "/write", json={**body, "review_key": clean["review_key"]}, headers=headers
        )
        assert stale.status_code == 409 and path.read_bytes() == before
        body, refreshed = await preview(edits)
        assert refreshed["editor_direct_save"]
        response = await client.post(
            endpoint + "/write",
            json={**body, "review_key": refreshed["review_key"]},
            headers=headers,
        )
        assert response.status_code == 202, response.text
        await manager.dispatch_next()
        saved = (await client.get(endpoint + "/library")).json()
        assert not set(edits).intersection(saved["protected_fields"])
        assert saved["values"]["title"] == "Updated title"
        assert saved["values"]["tags"] == "Signed\nNoir"
        assert saved["values"]["genres"] == "Noir\nMystery"
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            comicinfo = ET.fromstring(archive.read("ComicInfo.xml"))
            assert comicinfo.findtext("Tags") == "Signed, Noir"
            assert comicinfo.findtext("Genre") == "Noir, Mystery"
            assert ET.fromstring(archive.read("ComicInfo.xml")).findtext("Title") == "Updated title"
            metron = ET.fromstring(archive.read("MetronInfo.xml"))
            assert [n.text for n in metron.findall("Tags/Tag")] == ["Signed", "Noir"]
            assert [n.text for n in metron.findall("Genres/Genre")] == ["Noir", "Mystery"]
            assert metron.findtext("Stories/Story") == "Updated title"
            assert metron.findtext("Credits/Credit/Creator") == "New Writer"


async def test_file_write_keeps_explicit_xml_source_on_reopen(
    authenticated_client, sec_db, tmp_path, monkeypatch
):
    import pullbox.api.v1.issue_metadata_links as api

    manager = JobQueueManager(sec_db)
    manager.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
    monkeypatch.setattr(api, "_get_manager", lambda: manager)
    monkeypatch.setattr(api, "_schedule_dispatch", lambda manager: None)
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(sec_db, plan, path, "", "", ci_extra="<Title>Selected title</Title>")
        endpoint = f"/api/v1/issues/{issue}/metadata-editor"
        client = authenticated_client
        headers = csrf(client)
        revision = (await client.get(endpoint + "/library")).json()["revision"]
        body = {"library_revision": revision, "edits": {}}
        initial = await client.post(endpoint + "/preview", json=body, headers=headers)
        assert initial.status_code == 200, initial.text
        field = next(f for f in initial.json()["editor_fields"] if f["key"] == "issue.title")
        choice = next(o for o in field["options"] if o["source"] == "ComicInfo.xml")
        body["edits"]["title"] = {
            "source": "custom",
            "value": choice["value"],
            "protect": True,
            "selection": {"source": choice["source"], "proof": choice["proof"]},
        }
        preview = await client.post(endpoint + "/preview", json=body, headers=headers)
        assert preview.status_code == 200 and preview.json()["ready"], preview.text
        body["review_key"] = preview.json()["review_key"]
        submitted = await client.post(endpoint + "/write", json=body, headers=headers)
        assert submitted.status_code == 202, submitted.text
        await manager.dispatch_next()
        report = await client.get(f"/api/v1/issues/{issue}/file-metadata/job")
        assert report.json()["job"]["state"] == "COMPLETED", report.text
        saved = (await client.get(endpoint + "/library")).json()
        assert saved["source_labels"]["title"] == "ComicInfo.xml"
        assert saved["values"]["title"] == "Selected title"
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            assert (
                ET.fromstring(archive.read("MetronInfo.xml")).findtext("Stories/Story")
                == "Selected title"
            )


async def test_issue_editor_receipt_tracks_only_the_submitted_edit(
    authenticated_client, sec_db, tmp_path, monkeypatch
):
    import pullbox.api.v1.issue_metadata_links as api

    manager = JobQueueManager(sec_db)
    manager.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
    monkeypatch.setattr(api, "_get_manager", lambda: manager)
    monkeypatch.setattr(api, "_schedule_dispatch", lambda manager: None)
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        endpoint = f"/api/v1/issues/{issue}/metadata-editor"
        status = f"/api/v1/issues/{issue}/file-metadata/job"
        body = {"edits": {"title": {"source": "custom", "value": "Receipt test"}}}
        headers = csrf(authenticated_client)
        preview = await authenticated_client.post(endpoint + "/preview", json=body, headers=headers)
        key = "e5" * 16
        approval = {**body, "review_key": preview.json()["review_key"], "request_id": key}
        before = path.read_bytes(), path.stat().st_mtime_ns
        reply = await authenticated_client.post(endpoint + "/write", json=approval, headers=headers)
        assert reply.status_code == 202, reply.text
        job_id = reply.json()["job_id"]
        target = status + "?editor_request_id=" + key
        assert (await authenticated_client.get(target)).json()["job"]["id"] == job_id
        assert (await authenticated_client.get(target)).json()["job"]["state"] == "QUEUED"
        for missing in (
            status + "?editor_request_id=" + "12" * 16,
            target.replace(f"/issues/{issue}/", f"/issues/{issue + 1}/"),
        ):
            assert (await authenticated_client.get(missing)).json() == {"job": None}
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        # An explicitly repeated approval must not queue the same write twice.
        replay = await authenticated_client.post(
            endpoint + "/write", json=approval, headers=headers
        )
        assert replay.status_code == 202 and replay.json()["job_id"] == job_id
        changed = await authenticated_client.post(
            endpoint + "/write",
            json={**approval, "edits": {"title": {"source": "clear"}}},
            headers=headers,
        )
        assert changed.status_code == 409
        await manager.dispatch_next()
        after = path.read_bytes(), path.stat().st_mtime_ns
        assert before[0] != after[0]
        async with sec_db.begin() as session:
            unrelated = await manager.create_job(
                session, JobType.FILE_METADATA, "Other edit", {"issue_id": issue}
            )
        assert (await authenticated_client.get(status)).json()["job"]["id"] == unrelated.id
        report = (await authenticated_client.get(target)).json()["job"]
        assert report["state"] == "COMPLETED" and report["id"] == job_id, report
        replay = await authenticated_client.post(
            endpoint + "/write", json=approval, headers=headers
        )
        assert replay.json() == {"job_id": job_id, "state": "COMPLETED"}
        with ZipFile(path) as archive:
            assert ET.fromstring(archive.read("ComicInfo.xml")).findtext("Title") == "Receipt test"
            assert ET.fromstring(archive.read("MetronInfo.xml")).findtext("Stories/Story") == (
                "Receipt test"
            )
            assert archive.read("page.jpg") == b"page bytes"
        assert (path.read_bytes(), path.stat().st_mtime_ns) == after


async def test_adult_pair_requires_separate_confirmation_bound_to_preview(
    authenticated_client, sec_db, tmp_path, monkeypatch
):
    import pullbox.api.v1.issue_metadata_links as api

    manager = JobQueueManager(sec_db)
    manager.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
    monkeypatch.setattr(api, "_get_manager", lambda: manager)
    monkeypatch.setattr(api, "_schedule_dispatch", lambda manager: None)
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        before = path.read_bytes()
        issue_id = plan.target.binding.metadata.issues[0].local_id
        endpoint = f"/api/v1/issues/{issue_id}/metadata-editor"
        headers = csrf(authenticated_client)
        library = (await authenticated_client.get(endpoint + "/library")).json()
        draft = {
            "library_revision": library["revision"],
            "edits": {
                "content_rating": {
                    "source": "custom",
                    "value": "Parental Advisory",
                    "classification": "Adults Only",
                    "protect": False,
                }
            },
        }
        response = await authenticated_client.post(
            endpoint + "/preview", json=draft, headers=headers
        )
        assert response.status_code == 200, response.text
        report = response.json()
        assert report["rating_confirmation"] == "Adults Only" and not report["editor_direct_save"]
        approval = {**draft, "review_key": report["review_key"]}
        refused = await authenticated_client.post(
            endpoint + "/write", json=approval, headers=headers
        )
        assert refused.status_code == 409
        assert path.read_bytes() == before
        approval["confirmed_rating"] = "Adults Only"
        stale = await authenticated_client.post(
            endpoint + "/write", json={**approval, "review_key": "0" * 64}, headers=headers
        )
        assert stale.status_code == 409
        accepted = await authenticated_client.post(
            endpoint + "/write", json=approval, headers=headers
        )
        assert accepted.status_code == 202, accepted.text
        await manager.dispatch_next()
        with ZipFile(path) as archive:
            assert b"<AgeRating>Adults Only 18+</AgeRating>" in archive.read("ComicInfo.xml")
            assert b"<AgeRating>Adult</AgeRating>" in archive.read("MetronInfo.xml")
            assert archive.read("page.jpg") == b"page bytes"


async def test_editor_can_correct_agreeing_ratings_and_explicitly_clear_both(
    authenticated_client, sec_db, tmp_path, monkeypatch
):
    import pullbox.api.v1.issue_metadata_links as api

    manager = JobQueueManager(sec_db)
    manager.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
    monkeypatch.setattr(api, "_get_manager", lambda: manager)
    monkeypatch.setattr(api, "_schedule_dispatch", lambda manager: None)
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        issue_id = plan.target.binding.metadata.issues[0].local_id
        endpoint = f"/api/v1/issues/{issue_id}/metadata-editor"

        async def preview(edits):
            response = await authenticated_client.post(
                endpoint + "/preview", json={"edits": edits}, headers=csrf(authenticated_client)
            )
            assert response.status_code == 200, response.text
            return response.json()

        for old, new in [
            (None, "Teen"),
            ("Teen", "Everyone"),
            ("Everyone", "Unknown"),
            ("Unknown", None),
        ]:
            before = path.read_bytes()
            edit = {"source": "custom", "value": new} if new else {"source": "clear"}
            edits = {"age_rating": edit}
            report = await preview(edits)
            assert report["ready"] and report["editor_changed"]
            assert {
                c["document"]
                for c in report["changes"]
                if "AgeRating" in c["field"] and c["before"] == old and c["after"] == new
            } == {"ComicInfo.xml", "MetronInfo.xml"}
            assert path.read_bytes() == before
            response = await authenticated_client.post(
                endpoint + "/write",
                json={"edits": edits, "review_key": report["review_key"]},
                headers=csrf(authenticated_client),
            )
            assert response.status_code == 202, response.text
            await manager.dispatch_next()
            job = await authenticated_client.get(f"/api/v1/issues/{issue_id}/file-metadata/job")
            assert job.json()["job"]["state"] == "COMPLETED", job.text
            with ZipFile(path) as archive:
                for document in ("ComicInfo.xml", "MetronInfo.xml"):
                    assert ET.fromstring(archive.read(document)).findtext("AgeRating") == new
                assert archive.read("page.jpg") == b"page bytes"
            fields = {f["key"]: f for f in (await preview({}))["editor_fields"]}
            assert fields["issue.age_rating"]["current"] == (new or "")
            assert fields["issue.age_rating"]["overridden"]
            assert not fields["issue.age_rating"]["differs"]


@pytest.mark.parametrize("source,value", [("ComicInfo.xml", "PG"), ("MetronInfo.xml", "Explicit")])
async def test_editor_opens_when_embedded_rating_has_no_exact_equivalent(
    authenticated_client, sec_db, tmp_path, source, value
):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        with ZipFile(path, "w") as archive:
            archive.writestr("page.jpg", b"page bytes")
            root = source.split(".")[0]
            parent = "<Series><Name>Example</Name></Series>" if root == "MetronInfo" else ""
            archive.writestr(
                source,
                f"<{root}>{parent}<Number>50-X</Number><AgeRating>{value}</AgeRating></{root}>",
            )
        async with sec_db.begin() as session:
            row = await session.get(LibraryFile, plan.target.binding.library_file_id)
            row.file_size = path.stat().st_size
            row.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        before = path.read_bytes()
        issue_id = plan.target.binding.metadata.issues[0].local_id
        endpoint = f"/api/v1/issues/{issue_id}/metadata-editor/preview"

        async def preview(edits):
            return await authenticated_client.post(
                endpoint, json={"edits": edits}, headers=csrf(authenticated_client)
            )

        result = await preview({})
        assert result.status_code == 200, result.text
        assert not result.json()["ready"]
        rating = next(f for f in result.json()["editor_fields"] if f["key"] == "issue.age_rating")
        assert {"value": value, "source": source, "selectable": False} in rating["options"]
        assert (await preview({"age_rating": {"source": source}})).status_code == 409
        corrected = await preview({"age_rating": {"source": "custom", "value": "Teen"}})
        assert corrected.status_code == 200 and corrected.json()["ready"], corrected.text
        assert path.read_bytes() == before


@pytest.mark.parametrize(
    "edits",
    [
        {"issue_number_text": {"source": "custom", "value": "7"}},
        {"xml.Pages": {"source": "clear"}},
        {"xml.LastModified": {"source": "clear"}},
        {"xml.ResourceIDs": {"source": "clear"}},
        {"series.title": {"source": "custom", "value": "Other series"}},
        {"page_count": {"source": "custom", "value": "-1"}},
        {"cover_date": {"source": "custom", "value": "2026-02-30"}},
        {"title": {"source": "library", "value": "Client-injected value"}},
        {"age_rating": {"source": "custom", "value": "PG-13"}},
        {"imprint": {"source": "custom", "value": "Two\nlines"}},
        {"imprint": {"source": "custom", "value": "x" * 256}},
        {"story_arcs": {"source": "custom", "value": [{"name": "Same"}, {"name": "same"}]}},
        {"story_arcs": {"source": "custom", "value": [{"name": "One", "position": 0}]}},
        {"story_arcs": {"source": "custom", "value": [{"name": "One", "position": True}]}},
        {"story_arcs": {"source": "custom", "value": [{"name": "One", "id": "22"}]}},
        {"story_arcs": {"source": "custom", "value": [{"name": "One, Two"}]}},
        {"story_arcs": {"source": "custom", "value": "unpaired names"}},
        {"title": {"source": "custom", "value": [{"name": "Not a title"}]}},
        {"tags": {"source": "custom", "value": "City\ncity"}},
        {"tags": {"source": "custom", "value": "City,Night"}},
        {"tags": {"source": "custom", "value": "x" * 256}},
        {"tags": {"source": "custom", "value": "\n".join(map(str, range(129)))}},
    ],
)
async def test_editor_rejects_invalid_or_protected_edits(
    authenticated_client, sec_db, tmp_path, edits
):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        before = path.read_bytes()
        response = await authenticated_client.post(
            f"/api/v1/issues/{plan.target.binding.metadata.issues[0].local_id}/metadata-editor/preview",
            json={"edits": edits},
            headers=csrf(authenticated_client),
        )
        assert response.status_code in {409, 422}, response.text
        assert path.read_bytes() == before


async def test_editor_revalidates_approval_and_requires_csrf(
    authenticated_client, sec_db, tmp_path
):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        issue_id = plan.target.binding.metadata.issues[0].local_id
        endpoint = f"/api/v1/issues/{issue_id}/metadata-editor"
        body = {"edits": {"title": {"source": "custom", "value": "Reviewed"}}}
        assert (
            await authenticated_client.post(endpoint + "/preview", json=body)
        ).status_code == 403
        preview = await authenticated_client.post(
            endpoint + "/preview", json=body, headers=csrf(authenticated_client)
        )
        assert preview.status_code == 200, preview.text
        before = path.read_bytes()
        body["edits"]["title"]["value"] = "Not reviewed"
        response = await authenticated_client.post(
            endpoint + "/write",
            json={**body, "review_key": preview.json()["review_key"]},
            headers=csrf(authenticated_client),
        )
        assert response.status_code == 409
        assert path.read_bytes() == before


async def test_editor_does_not_convert_or_mutate_referenced_files(
    authenticated_client, sec_db, tmp_path
):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        issue_id = plan.target.binding.metadata.issues[0].local_id
        async with sec_db.begin() as session:
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.storage_mode = LibraryFileStorageMode.REFERENCED
        before = path.read_bytes()
        response = await authenticated_client.post(
            f"/api/v1/issues/{issue_id}/metadata-editor/preview",
            json={},
            headers=csrf(authenticated_client),
        )
        assert response.status_code == 409
        assert "kept in place" in response.text
        assert path.read_bytes() == before
        renamed = path.with_suffix(".cbr")
        path.rename(renamed)
        async with sec_db.begin() as session:
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.storage_mode = LibraryFileStorageMode.MANAGED
            file.file_path = str(renamed)
            file.file_name = renamed.name
            file.file_modified_at = datetime.fromtimestamp(renamed.stat().st_mtime, UTC)
        response = await authenticated_client.post(
            f"/api/v1/issues/{issue_id}/metadata-editor/preview",
            json={},
            headers=csrf(authenticated_client),
        )
        assert response.status_code == 409
        assert "Convert" in response.text
        assert renamed.read_bytes() == before


@pytest.mark.parametrize("diverged", [False, True])
@pytest.mark.parametrize("changed", [True, False])
async def test_manual_refresh_updates_only_aligned_comic(
    authenticated_client, sec_db, tmp_path, monkeypatch, diverged, changed
):
    from datetime import UTC, datetime

    import pullbox.api.v1.issue_metadata_links as api
    from pullbox.models import Issue, LibraryFile
    from pullbox.models.config import SystemConfig
    from pullbox.schemas.issue_metadata_links import IssueRefreshRead

    manager = JobQueueManager(sec_db)
    manager.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
    monkeypatch.setattr(api, "_get_manager", lambda: manager)
    monkeypatch.setattr(api, "_schedule_dispatch", lambda manager: None)
    async with prepared(
        sec_db,
        tmp_path,
        comicinfo="<ComicInfo><Number>50-X</Number><Title>Original</Title></ComicInfo>",
    ) as (path, staged, plan):
        issue_id = plan.target.binding.metadata.issues[0].local_id
        path.write_bytes(staged.path.read_bytes())
        async with sec_db.begin() as session:
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            issue = await session.get(Issue, issue_id)
            issue.title = "Different from the file" if diverged else "Original"
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))

        async def refresh(session, ident, **kwargs):
            obj = await session.get(Issue, ident)
            if changed:
                obj.title = "Updated title"
            await session.flush()
            return IssueRefreshRead(issue_id=ident, outcomes=[])

        monkeypatch.setattr(api, "refresh_issue_from_sources", refresh)
        before = path.read_bytes()
        unchanged_at = path.stat().st_mtime_ns
        response = await authenticated_client.post(
            f"/api/v1/issues/{issue_id}/refresh-metadata", headers=csrf(authenticated_client)
        )
        assert response.status_code == 200, response.text
        assert response.json().get("file_sync") == (
            "review" if diverged else "queued" if changed else "current"
        ), response.text
        await manager.dispatch_next()
        if diverged or not changed:
            assert path.read_bytes() == before
            assert path.stat().st_mtime_ns == unchanged_at
            return
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            assert ET.fromstring(archive.read("ComicInfo.xml")).findtext("Title") == "Updated title"
            assert (
                ET.fromstring(archive.read("MetronInfo.xml")).findtext("Stories/Story")
                == "Updated title"
            )
