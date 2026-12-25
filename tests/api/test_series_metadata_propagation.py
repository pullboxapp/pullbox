"""Explicit series propagation preserves canonical records and comic pages."""

from datetime import UTC, datetime
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest

from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.series_metadata_editor import SeriesMetadataEditorReview
from pullbox.services.issue_file_metadata_recovery import recover_file_metadata_jobs
from pullbox.services.series_metadata_editor import prepare_series_editor, save_series_editor
from pullbox.utilities.executors.file_metadata import FileMetadataExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobType
from tests.api.test_issue_archive_metadata import sec_db as _sec_db
from tests.api.test_metadata_sources_api import csrf
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared

pytest_plugins = ["conftest_security"]
sec_db = _sec_db


@pytest.fixture
def queue(sec_db, monkeypatch):
    import pullbox.api.v1.series_metadata_links as api

    manager = JobQueueManager(sec_db)
    manager.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
    monkeypatch.setattr(api, "_get_manager", lambda: manager)
    monkeypatch.setattr(api, "_schedule_dispatch", lambda manager: None)
    return manager


async def seed_pair(factory, path, staged, plan):
    path.write_bytes(staged.path.read_bytes())
    async with factory.begin() as session:
        file = await session.get(LibraryFile, plan.target.binding.library_file_id)
        file.file_size = path.stat().st_size
        file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        series = await session.get(Series, plan.target.binding.metadata.series.local_id)
        series.title = "Corrected series"
        issue = await session.get(Issue, file.issue_id)
        issue.description = "New library summary must not propagate"


async def test_preview_then_selected_write_preserves_canonical_and_pages(
    authenticated_client, sec_db, tmp_path, queue
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        await seed_pair(sec_db, path, staged, plan)
        series_id = plan.target.binding.metadata.series.local_id
        issue_id = plan.target.binding.metadata.issues[0].local_id
        endpoint = f"/api/v1/series/{series_id}/metadata-propagation"
        before = path.read_bytes()
        response = await authenticated_client.post(
            endpoint + "/preview", json={"fields": ["title"]}, headers=csrf(authenticated_client)
        )
        assert response.status_code == 202, response.text
        await queue.dispatch_next()
        report = (await authenticated_client.get(endpoint + "/job")).json()
        assert report["counts"]["ready"] == 1, report
        assert report["targets"][0]["changes"]
        assert path.read_bytes() == before
        async with sec_db() as session:
            series_before = (await session.get(Series, series_id)).updated_at
            issue_before = (await session.get(Issue, issue_id)).updated_at
        response = await authenticated_client.post(
            endpoint + "/write",
            json={"job_id": report["job"]["id"], "issue_ids": [issue_id]},
            headers=csrf(authenticated_client),
        )
        assert response.status_code == 202, response.text
        await queue.dispatch_next()
        result = (await authenticated_client.get(endpoint + "/job")).json()
        assert result["counts"]["written"] == 1, result
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            ci = ET.fromstring(archive.read("ComicInfo.xml"))
            mi = ET.fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("Series") == mi.findtext("Series/Name") == "Corrected series"
            assert not ci.findtext("Summary") and not mi.findtext("Summary")
        async with sec_db() as session:
            assert (await session.get(Series, series_id)).updated_at == series_before
            issue = await session.get(Issue, issue_id)
            assert issue.updated_at == issue_before
            assert issue.description == "New library summary must not propagate"
        again = await authenticated_client.post(
            endpoint + "/preview", json={"fields": ["title"]}, headers=csrf(authenticated_client)
        )
        assert again.status_code == 202
        await queue.dispatch_next()
        report = (await authenticated_client.get(endpoint + "/job")).json()
        assert report["counts"]["current"] == 1, report


async def test_changed_publication_requires_review_before_retry_without_replaying(
    authenticated_client, sec_db, tmp_path, queue, monkeypatch
):
    from dataclasses import replace
    from uuid import UUID, uuid4

    from sqlalchemy import select

    from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication
    from pullbox.services import issue_file_metadata
    from pullbox.services.archive_metadata_publication import load_archive_publication
    from pullbox.services.series_metadata_propagation import interrupted_write_item
    from pullbox.utilities.models import UtilityJob

    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        await seed_pair(sec_db, path, staged, plan)
        series_id = plan.target.binding.metadata.series.local_id
        issue_id = plan.target.binding.metadata.issues[0].local_id
        endpoint = f"/api/v1/series/{series_id}/metadata-propagation"
        headers = csrf(authenticated_client)
        response = await authenticated_client.post(
            endpoint + "/preview", json={"fields": ["title"]}, headers=headers
        )
        assert response.status_code == 202
        await queue.dispatch_next()
        preview = (await authenticated_client.get(endpoint + "/job")).json()
        assert preview["ready_ids"] == [issue_id]
        response = await authenticated_client.post(
            endpoint + "/write",
            json={"job_id": preview["job"]["id"], "issue_ids": [issue_id]},
            headers=headers,
        )
        assert response.status_code == 202
        external = path.with_name("external.cbz")
        with ZipFile(external, "w") as comic:
            comic.writestr("external.jpg", b"replacement page")
        expected = external.read_bytes(), external.stat().st_ino, external.stat().st_mtime_ns
        publish = issue_file_metadata.publish_archive_publication

        async def lose_result(session, operation):
            await publish(session, operation)
            external.replace(path)
            raise OSError("Interrupted before commit")

        monkeypatch.setattr(issue_file_metadata, "publish_archive_publication", lose_result)
        await queue.dispatch_next()
        report = (await authenticated_client.get(endpoint + "/job")).json()
        job_id = report["job"]["id"]
        assert report["counts"] == {"attention": 1} and not report["retryable"]
        assert "left unchanged" in report["targets"][0]["reason"]
        async with sec_db() as session:
            operation_id = await session.scalar(
                select(ArchiveMetadataPublication.operation_id).where(
                    ArchiveMetadataPublication.active_file_id == plan.target.binding.library_file_id
                )
            )
            receipt = await load_archive_publication(session, UUID(operation_id))
            job = await session.get(UtilityJob, job_id)
            item = await interrupted_write_item(session, job, receipt)
            assert item is not None
            assert (
                await interrupted_write_item(session, job, replace(receipt, operation_id=uuid4()))
                is None
            )
            item.before_state = '{"target_index":false}'
            assert await interrupted_write_item(session, job, receipt) is None
            await session.rollback()
        for _ in range(2):
            await recover_file_metadata_jobs(sec_db)
            async with sec_db() as session:
                assert (await session.get(UtilityJob, job_id)).failed_items == 1
        retry = await authenticated_client.post(
            endpoint + "/retry", json={"job_id": job_id}, headers=headers
        )
        assert retry.status_code == 409 and "Preview comic files" in retry.text
        assert (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) == expected


async def test_saved_total_volumes_reaches_only_an_explicitly_approved_comic(
    authenticated_client, sec_db, tmp_path, queue
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        await seed_pair(sec_db, path, staged, plan)
        series_id = plan.target.binding.metadata.series.local_id
        issue_id = plan.target.binding.metadata.issues[0].local_id
        before = path.read_bytes(), path.stat().st_mtime_ns
        review = SeriesMetadataEditorReview.model_validate(
            {"mode": "library_only", "edits": {"volume_count": {"action": "set", "value": 7}}}
        )
        async with sec_db() as session:
            preview = await prepare_series_editor(session, series_id, review)
        async with sec_db() as session:
            await save_series_editor(session, series_id, review, preview.preview.review_key)
            await session.commit()
        endpoint = f"/api/v1/series/{series_id}/metadata-propagation"

        async def preview_count():
            response = await authenticated_client.post(
                endpoint + "/preview",
                json={"fields": ["volume_count"]},
                headers=csrf(authenticated_client),
            )
            assert response.status_code == 202, response.text
            await queue.dispatch_next()
            return (await authenticated_client.get(endpoint + "/job")).json()

        report = await preview_count()
        assert report["counts"]["ready"] == 1, report
        changes = report["targets"][0]["changes"]
        assert len(changes) == 1 and changes[0]["field"].endswith("/VolumeCount[1]")
        assert changes[0]["after"] == "7" and changes[0]["document"] == "MetronInfo.xml"
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        response = await authenticated_client.post(
            endpoint + "/write",
            json={"job_id": report["job"]["id"], "issue_ids": [issue_id]},
            headers=csrf(authenticated_client),
        )
        assert response.status_code == 202, response.text
        await queue.dispatch_next()
        assert (await authenticated_client.get(endpoint + "/job")).json()["counts"]["written"] == 1
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            assert (
                ET.fromstring(archive.read("MetronInfo.xml")).findtext("Series/VolumeCount") == "7"
            )
        assert (await preview_count())["counts"]["current"] == 1


async def test_publication_title_write_changes_only_the_selected_ready_comic(
    authenticated_client, sec_db, tmp_path, queue
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        await seed_pair(sec_db, path, staged, plan)
        series_id = plan.target.binding.metadata.series.local_id
        issue_id = plan.target.binding.metadata.issues[0].local_id
        endpoint = f"/api/v1/series/{series_id}/metadata-propagation"
        sibling = path.with_name("sibling.cbz")
        with ZipFile(sibling, "w") as archive:
            archive.writestr("page.jpg", b"sibling page")
            archive.writestr(
                "ComicInfo.xml",
                "<ComicInfo><Series>Example</Series><Number>51</Number></ComicInfo>",
            )
            archive.writestr(
                "MetronInfo.xml",
                "<MetronInfo><Series><Name>Example</Name></Series><Number>51</Number></MetronInfo>",
            )
        async with sec_db.begin() as session:
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            other = Issue(series_id=series_id, issue_number=51)
            session.add(other)
            await session.flush()
            session.add(
                IssueExternalIdentity(
                    issue_id=other.id,
                    identity_namespace="metron",
                    external_id="43",
                    verification_state="verified",
                    evidence_kind="provider_result",
                )
            )
            session.add(
                LibraryFile(
                    file_path=str(sibling),
                    file_name=sibling.name,
                    file_format=file.file_format,
                    file_size=sibling.stat().st_size,
                    file_modified_at=datetime.fromtimestamp(sibling.stat().st_mtime, UTC),
                    issue_id=other.id,
                    library_root_id=file.library_root_id,
                )
            )
        review = SeriesMetadataEditorReview.model_validate(
            {
                "mode": "library_only",
                "edits": {
                    "publication_titles": {
                        "action": "set",
                        "value": [{"name": "Le Port", "language": "fr"}],
                    }
                },
            }
        )
        async with sec_db() as session:
            key = (await prepare_series_editor(session, series_id, review)).preview.review_key
        async with sec_db() as session:
            await save_series_editor(session, series_id, review, key)
            await session.commit()
        with ZipFile(path) as archive:
            original_ci = archive.read("ComicInfo.xml")
        prior = path.read_bytes(), path.stat().st_mtime_ns
        other_prior = sibling.read_bytes(), sibling.stat().st_mtime_ns

        async def preview():
            response = await authenticated_client.post(
                endpoint + "/preview",
                json={"fields": ["publication_titles"]},
                headers=csrf(authenticated_client),
            )
            assert response.status_code == 202, response.text
            await queue.dispatch_next()
            return (await authenticated_client.get(endpoint + "/job")).json()

        report = await preview()
        assert report["counts"] == {"ready": 2}, [row["reason"] for row in report["targets"]]
        assert all(
            (c["document"] == "MetronInfo.xml" and "/AlternativeNames" in c["field"])
            or (
                c["field"] in {"ComicInfo/PageCount[1]", "MetronInfo/PageCount[1]"}
                and c["after"] == "1"
            )
            for row in report["targets"]
            for c in row["changes"]
        )
        assert all(
            any(c["after"] == "Le Port" for c in row["changes"]) for row in report["targets"]
        )
        assert (path.read_bytes(), path.stat().st_mtime_ns) == prior
        result = await authenticated_client.post(
            endpoint + "/write",
            json={"job_id": report["job"]["id"], "issue_ids": [issue_id]},
            headers=csrf(authenticated_client),
        )
        assert result.status_code == 202, result.text
        await queue.dispatch_next()
        assert (await authenticated_client.get(endpoint + "/job")).json()["counts"] == {
            "written": 1
        }
        with ZipFile(path) as archive:
            node = ET.fromstring(archive.read("MetronInfo.xml")).find(
                "Series/AlternativeNames/AlternativeName"
            )
            assert node.text == "Le Port" and node.attrib == {"lang": "fr"}
            assert archive.read("ComicInfo.xml") == original_ci
            assert archive.read("page.jpg") == b"page bytes"
        assert (await preview())["counts"] == {"ready": 1, "current": 1}
        assert (sibling.read_bytes(), sibling.stat().st_mtime_ns) == other_prior


async def seed_protected_titles(factory, path, staged, plan, *, without_native_ids=False):
    with ZipFile(staged.path) as original, ZipFile(path, "w") as replacement:
        for member in original.namelist():
            content = original.read(member)
            if without_native_ids and member == "ComicInfo.xml":
                content = b"<ComicInfo><Series>Example</Series><Number>50-X</Number></ComicInfo>"
            if member == "MetronInfo.xml":
                root = ET.fromstring(
                    b"<MetronInfo><Series><Name>Example</Name></Series><Number>50-X</Number></MetronInfo>"
                    if without_native_ids
                    else content
                )
                group = ET.SubElement(root.find("Series"), "AlternativeNames")
                ET.SubElement(group, "AlternativeName", id="private-a", lang="fr").text = "Le Port"
                ET.SubElement(group, "AlternativeName", id="private-b").text = "Port & Sea"
                ET.SubElement(group, "AlternativeName").text = "Unprotected title"
                content = ET.tostring(root)
            replacement.writestr(member, content)
    async with factory.begin() as session:
        file = await session.get(LibraryFile, plan.target.binding.library_file_id)
        file.file_size = path.stat().st_size
        file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)


@pytest.mark.parametrize("stale", [None, "file", "parent"])
async def test_blocked_preview_identifies_titles_and_a_fresh_review_preserves_resource_ids(
    authenticated_client, sec_db, tmp_path, queue, monkeypatch, stale
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        await seed_protected_titles(
            sec_db, path, staged, plan, without_native_ids=stale == "parent"
        )
        issue_id = plan.target.binding.metadata.issues[0].local_id
        series_id = plan.target.binding.metadata.series.local_id
        endpoint = f"/api/v1/series/{series_id}/metadata-propagation"
        titles = [{"name": "Le Port", "language": "fr"}, {"name": "Port & Sea", "language": "en"}]
        prior = path.read_bytes(), path.stat().st_mtime_ns

        async def preview():
            response = await authenticated_client.post(
                endpoint + "/preview",
                json={"fields": ["publication_titles"]},
                headers=csrf(authenticated_client),
            )
            assert response.status_code == 202, response.text
            if stale == "parent":
                async with sec_db.begin() as session:
                    other = Series(title="Other series", sort_title="Other series", year_start=1992)
                    session.add(other)
                    await session.flush()
                    session.add(
                        SeriesExternalIdentity(
                            series_id=other.id,
                            identity_namespace="metron",
                            external_id="99",
                            verification_state="verified",
                            evidence_kind="provider_result",
                        )
                    )
                    (await session.get(Issue, issue_id)).series_id = other.id
            if stale == "file":
                from pullbox.services.archive_metadata_binding import (
                    ArchiveMetadataBindingError,
                    ArchiveMetadataTarget,
                )

                def replaced(self):
                    raise ArchiveMetadataBindingError("source_changed")

                monkeypatch.setattr(ArchiveMetadataTarget, "check_unchanged", replaced)
            await queue.dispatch_next()
            return (await authenticated_client.get(endpoint + "/job")).json()

        blocked = await preview()
        row = blocked["targets"][0]
        if stale:
            assert row["outcome"] == "attention" and "protected_titles" not in row, row
            assert "Preview again" in row["reason"]
            assert (path.read_bytes(), path.stat().st_mtime_ns) == prior
            return
        assert row.get("protected_titles") == {"entries": titles, "not_shown": 0}, row
        assert blocked["ready_ids"] == [] and blocked["counts"] == {"attention": 1}
        assert "Clear value" not in row["reason"]
        assert "private-" not in str(blocked)
        assert "Unprotected title" not in str(blocked)
        write = await authenticated_client.post(
            endpoint + "/write",
            json={"job_id": blocked["job"]["id"], "issue_ids": [issue_id]},
            headers=csrf(authenticated_client),
        )
        assert write.status_code == 409
        assert (path.read_bytes(), path.stat().st_mtime_ns) == prior

        review = SeriesMetadataEditorReview.model_validate(
            {
                "mode": "library_only",
                "edits": {
                    "publication_titles": {
                        "action": "set",
                        "value": row["protected_titles"]["entries"],
                    }
                },
            }
        )
        async with sec_db() as session:
            key = (await prepare_series_editor(session, series_id, review)).preview.review_key
        async with sec_db() as session:
            await save_series_editor(session, series_id, review, key)
            await session.commit()
        ready = await preview()
        assert ready["ready_ids"] == [issue_id]
        assert (path.read_bytes(), path.stat().st_mtime_ns) == prior
        write = await authenticated_client.post(
            endpoint + "/write",
            json={"job_id": ready["job"]["id"], "issue_ids": [issue_id]},
            headers=csrf(authenticated_client),
        )
        assert write.status_code == 202
        await queue.dispatch_next()
        assert (await authenticated_client.get(endpoint + "/job")).json()["counts"] == {
            "written": 1
        }
        with ZipFile(path) as archive, ZipFile(staged.path) as original:
            assert archive.read("ComicInfo.xml") == original.read("ComicInfo.xml")
            assert archive.read("page.jpg") == original.read("page.jpg")
            nodes = ET.fromstring(archive.read("MetronInfo.xml")).findall(
                "Series/AlternativeNames/AlternativeName"
            )
            assert [(n.text, n.attrib) for n in nodes] == [
                ("Le Port", {"id": "private-a", "lang": "fr"}),
                ("Port & Sea", {"id": "private-b"}),
            ]


@pytest.mark.parametrize("change", ["series", "file"])
@pytest.mark.parametrize("cancel_before_start", [False, True])
async def test_changed_approval_is_actionable_without_rewriting(
    authenticated_client, sec_db, tmp_path, queue, change, cancel_before_start, monkeypatch
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        await seed_pair(sec_db, path, staged, plan)
        endpoint = (
            f"/api/v1/series/{plan.target.binding.metadata.series.local_id}/metadata-propagation"
        )
        await authenticated_client.post(
            endpoint + "/preview", json={"fields": ["title"]}, headers=csrf(authenticated_client)
        )
        await queue.dispatch_next()
        report = (await authenticated_client.get(endpoint + "/job")).json()

        async def approve():
            response = await authenticated_client.post(
                endpoint + "/write",
                json={"job_id": report["job"]["id"], "issue_ids": report["ready_ids"]},
                headers=csrf(authenticated_client),
            )
            assert response.status_code == 202, response.text
            return response.json()["job_id"]

        if cancel_before_start:
            from pullbox.utilities import router as utility_routes

            monkeypatch.setattr(utility_routes, "_get_manager", lambda: queue)
            job_id = await approve()
            cancel = await authenticated_client.post(
                f"/api/v1/utilities/jobs/{job_id}/cancel", headers=csrf(authenticated_client)
            )
            assert cancel.status_code == 200 and cancel.json()["status"] == "cancelled"
        if change == "series":
            async with sec_db.begin() as session:
                series = await session.get(Series, plan.target.binding.metadata.series.local_id)
                series.title = "Changed after preview"
        else:
            with ZipFile(path, "a") as archive:
                archive.writestr("new-page.jpg", b"new content")
        original = path.read_bytes()
        if cancel_before_start:
            retry = await authenticated_client.post(
                endpoint + "/retry", json={"job_id": job_id}, headers=csrf(authenticated_client)
            )
            assert retry.status_code == 202, retry.text
        else:
            await approve()
        await queue.dispatch_next()
        report = (await authenticated_client.get(endpoint + "/job")).json()
        assert report["counts"]["attention"] == 1, report
        assert "Preview again" in report["targets"][0]["reason"]
        assert path.read_bytes() == original


async def test_missing_pair_is_reviewable_not_silently_filled_or_written(
    authenticated_client, sec_db, tmp_path, queue
):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        endpoint = (
            f"/api/v1/series/{plan.target.binding.metadata.series.local_id}/metadata-propagation"
        )
        original = path.read_bytes()
        response = await authenticated_client.post(
            endpoint + "/preview", json={"fields": ["title"]}, headers=csrf(authenticated_client)
        )
        assert response.status_code == 202
        await queue.dispatch_next()
        report = (await authenticated_client.get(endpoint + "/job")).json()
        assert report["counts"]["attention"] == 1, report
        assert "Edit metadata" in report["targets"][0]["reason"]
        assert "Review comic file" in report["targets"][0]["reason"]
        assert path.read_bytes() == original


@pytest.mark.parametrize("fields", [[], ["description"], ["issue_count"], ["issue_number_text"]])
async def test_only_explicit_shared_fields_are_accepted(authenticated_client, fields):
    response = await authenticated_client.post(
        "/api/v1/series/1/metadata-propagation/preview",
        json={"fields": fields},
        headers=csrf(authenticated_client),
    )
    assert response.status_code == 422


async def test_missing_selection_does_not_approve_every_ready_file(
    authenticated_client, sec_db, tmp_path, queue
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        await seed_pair(sec_db, path, staged, plan)
        series_id = plan.target.binding.metadata.series.local_id
        endpoint = f"/api/v1/series/{series_id}/metadata-propagation"
        await authenticated_client.post(
            endpoint + "/preview", json={"fields": ["title"]}, headers=csrf(authenticated_client)
        )
        await queue.dispatch_next()
        report = (await authenticated_client.get(endpoint + "/job")).json()
        assert report["counts"] == {"ready": 1}
        for selection in ({}, {"issue_ids": None}, {"issue_ids": []}):
            response = await authenticated_client.post(
                endpoint + "/write",
                json={"job_id": report["job"]["id"], **selection},
                headers=csrf(authenticated_client),
            )
            assert response.status_code == 422
        assert (await authenticated_client.get(endpoint + "/job")).json()["job"]["id"] == report[
            "job"
        ]["id"]


async def test_cross_series_approval_and_unknown_selection_are_rejected(
    authenticated_client, sec_db, tmp_path, queue
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        await seed_pair(sec_db, path, staged, plan)
        endpoint = (
            f"/api/v1/series/{plan.target.binding.metadata.series.local_id}/metadata-propagation"
        )
        no_csrf = await authenticated_client.post(endpoint + "/preview", json={"fields": ["title"]})
        assert no_csrf.status_code == 403
        await authenticated_client.post(
            endpoint + "/preview", json={"fields": ["title"]}, headers=csrf(authenticated_client)
        )
        await queue.dispatch_next()
        report = (await authenticated_client.get(endpoint + "/job")).json()
        for url, selected in [
            (endpoint, [99999]),
            ("/api/v1/series/99999/metadata-propagation", report["ready_ids"]),
        ]:
            response = await authenticated_client.post(
                url + "/write",
                json={"job_id": report["job"]["id"], "issue_ids": selected},
                headers=csrf(authenticated_client),
            )
            assert response.status_code == 409


async def test_retry_recovers_published_receipt_without_rewriting(
    authenticated_client, sec_db, tmp_path, queue, monkeypatch
):
    import pullbox.utilities.executors.series_metadata_propagation as executor

    writer = executor.write_file_metadata

    async def lost_response(*args, **kwargs):
        await writer(*args, **kwargs)
        raise OSError("Simulated lost job completion after durable publication")

    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        await seed_pair(sec_db, path, staged, plan)
        series_id = plan.target.binding.metadata.series.local_id
        endpoint = f"/api/v1/series/{series_id}/metadata-propagation"
        await authenticated_client.post(
            endpoint + "/preview", json={"fields": ["title"]}, headers=csrf(authenticated_client)
        )
        await queue.dispatch_next()
        report = (await authenticated_client.get(endpoint + "/job")).json()
        await authenticated_client.post(
            endpoint + "/write",
            json={"job_id": report["job"]["id"], "issue_ids": report["ready_ids"]},
            headers=csrf(authenticated_client),
        )
        monkeypatch.setattr(executor, "write_file_metadata", lost_response)
        await queue.dispatch_next()
        failed = (await authenticated_client.get(endpoint + "/job")).json()
        assert failed["retryable"] and failed["counts"]["attention"] == 1
        before = path.read_bytes(), path.stat()
        monkeypatch.setattr(executor, "write_file_metadata", writer)
        retry = await authenticated_client.post(
            endpoint + "/retry",
            json={"job_id": failed["job"]["id"]},
            headers=csrf(authenticated_client),
        )
        assert retry.status_code == 202, retry.text
        await queue.dispatch_next()
        report = (await authenticated_client.get(endpoint + "/job")).json()
        assert report["counts"]["written"] == 1, report
        assert (path.read_bytes(), path.stat()) == before


async def test_referenced_file_and_import_protection_remain_fail_closed(
    authenticated_client, sec_db, tmp_path, queue, monkeypatch
):
    import pullbox.services.issue_file_metadata as service
    from pullbox.models.library import LibraryFileStorageMode
    from pullbox.services.archive_metadata_binding import ArchiveMetadataBindingError

    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        await seed_pair(sec_db, path, staged, plan)
        endpoint = (
            f"/api/v1/series/{plan.target.binding.metadata.series.local_id}/metadata-propagation"
        )
        original = path.read_bytes(), path.stat()
        async with sec_db.begin() as session:
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.storage_mode = LibraryFileStorageMode.REFERENCED
        await authenticated_client.post(
            endpoint + "/preview", json={"fields": ["title"]}, headers=csrf(authenticated_client)
        )
        await queue.dispatch_next()
        report = (await authenticated_client.get(endpoint + "/job")).json()
        assert "kept in place" in report["targets"][0]["reason"]
        async with sec_db.begin() as session:
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.storage_mode = LibraryFileStorageMode.MANAGED

        async def protected(*args, **kwargs):
            raise ArchiveMetadataBindingError("import_operation_active")

        monkeypatch.setattr(service, "_require_no_import_owner", protected)
        await authenticated_client.post(
            endpoint + "/preview", json={"fields": ["title"]}, headers=csrf(authenticated_client)
        )
        await queue.dispatch_next()
        report = (await authenticated_client.get(endpoint + "/job")).json()
        assert "unfinished import" in report["targets"][0]["reason"]
        assert (path.read_bytes(), path.stat()) == original


@pytest.mark.parametrize("enabled,diverged", [(True, False), (True, True), (False, False)])
async def test_series_save_syncs_only_unchanged_managed_values(
    authenticated_client, sec_db, tmp_path, queue, enabled, diverged
):
    from pullbox.models.config import SystemConfig

    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        await seed_pair(sec_db, path, staged, plan)
        sid = plan.target.binding.metadata.series.local_id
        async with sec_db.begin() as session:
            series = await session.get(Series, sid)
            if not diverged:
                series.title = "Example"
            if enabled:
                await session.merge(
                    SystemConfig(key="metadata_sync_comics", value="true", value_type="bool")
                )
        client = authenticated_client
        url = f"/api/v1/series/{sid}/metadata-editor"
        headers = csrf(client)
        body = {"mode": "library_only", "edits": {"title": {"action": "set", "value": "New title"}}}
        before = path.read_bytes()
        opened = await client.post(url + "/preview", json=body, headers=headers)
        assert opened.status_code == 200, opened.text
        saved = await client.post(
            url + "/write",
            json={**body, "review_key": opened.json()["review_key"]},
            headers=headers,
        )
        assert saved.status_code == 202, saved.text
        assert saved.json().get("comics_queued", False) is enabled
        assert path.read_bytes() == before
        await queue.dispatch_next()
        await queue.dispatch_next()
        result = (await client.get(f"/api/v1/series/{sid}/metadata-propagation/job")).json()
        if not enabled:
            assert result["job"] is None and path.read_bytes() == before
            return
        assert result["job"] and result["mode"] == "sync", result
        if diverged:
            assert path.read_bytes() == before and result["counts"]["attention"] == 1
            return
        assert result["counts"] == {"written": 1}, result
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            ci = ET.fromstring(archive.read("ComicInfo.xml"))
            mi = ET.fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("Series") == mi.findtext("Series/Name") == "New title"
            assert not ci.findtext("Summary")


@pytest.mark.parametrize(
    ("changed", "diverged", "outcome"),
    [
        (True, False, "written"),
        (False, False, "current"),
        (False, "title", "attention"),
        (True, "title", "attention"),
        (True, "year", "attention"),
        (False, "edition", "current"),
        (True, "edition", "written"),
    ],
)
async def test_refresh_synchronizes_changed_series_fields(
    authenticated_client, sec_db, tmp_path, queue, monkeypatch, changed, diverged, outcome
):
    from pullbox.models.config import SystemConfig
    from pullbox.services import metadata_series_refresh
    from pullbox.utilities import router as utilities

    monkeypatch.setattr(utilities, "_get_manager", lambda: queue)
    monkeypatch.setattr(utilities, "_schedule_dispatch", lambda manager: None)
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        await seed_pair(sec_db, path, staged, plan)
        sid = plan.target.binding.metadata.series.local_id
        if diverged == "edition":
            with ZipFile(path) as archive:
                entries = {name: archive.read(name) for name in archive.namelist()}
            for doc in ("ComicInfo.xml", "MetronInfo.xml"):
                assert b"Single Issue" in entries[doc]
                entries[doc] = entries[doc].replace(b"Single Issue", b"Limited Series")
            with ZipFile(path, "w") as archive:
                for name, data in entries.items():
                    archive.writestr(name, data)
        async with sec_db.begin() as session:
            if diverged == "edition":
                file = await session.get(LibraryFile, plan.target.binding.library_file_id)
                file.file_size = path.stat().st_size
                file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            series = await session.get(Series, sid)
            series.title = "Other title" if diverged == "title" else "Example"
            if diverged == "year":
                series.year_start = 1986
            await session.merge(
                SystemConfig(key="metadata_sync_comics", value="true", value_type="bool")
            )

        async def refresh(
            session, series_id, *, defer_unverified, link_metron_ids, locg, stepwise=False
        ):
            assert locg is None
            assert defer_unverified and link_metron_ids
            series = await session.get(Series, series_id)
            if changed:
                series.title = "Updated series"
            await session.flush()
            return metadata_series_refresh.SeriesCatalogRefresh(series, ())

        monkeypatch.setattr(metadata_series_refresh, "refresh_series_catalog_from_sources", refresh)
        client = authenticated_client
        before = path.read_bytes(), path.stat().st_mtime_ns
        response = await client.post(f"/api/v1/series/{sid}/refresh", headers=csrf(client))
        assert response.status_code == 200, response.text
        await queue.dispatch_next()
        report = (await client.get(f"/api/v1/series/{sid}/metadata-propagation/job")).json()
        assert report["job"] and report["counts"] == {outcome: 1}, report
        if outcome == "attention":
            row = report["targets"][0]
            assert not report["retryable"]
            assert row["file_name"] == path.name and row["changes"], row
            assert any(change["field"] == "ComicInfo/Series[1]" for change in row["changes"])
            if diverged == "year":
                assert any(change["field"].endswith("/StartYear[1]") for change in row["changes"])
        if outcome != "written":
            assert before == (path.read_bytes(), path.stat().st_mtime_ns)
            return
        with ZipFile(path) as archive:
            if diverged == "edition":
                for doc in ("ComicInfo.xml", "MetronInfo.xml"):
                    assert b"Limited Series" in archive.read(doc)
            assert (
                ET.fromstring(archive.read("ComicInfo.xml")).findtext("Series") == "Updated series"
            )
            assert (
                ET.fromstring(archive.read("MetronInfo.xml")).findtext("Series/Name")
                == "Updated series"
            )


async def test_one_series_save_synchronizes_library_sidecar_and_both_documents(
    authenticated_client, sec_db, tmp_path, queue
):
    import json

    from pullbox.models.config import SystemConfig

    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        await seed_pair(sec_db, path, staged, plan)
        folder = path.parent / "Example"
        folder.mkdir()
        path = path.rename(folder / path.name)
        sid = plan.target.binding.metadata.series.local_id
        async with sec_db.begin() as session:
            series = await session.get(Series, sid)
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_path = str(path)
            series.title = "Example"
            series.path = str(folder)
            series.library_root_id = file.library_root_id
            for key in ("series_sidecars_on_refresh", "metadata_sync_comics"):
                session.add(SystemConfig(key=key, value="true", value_type="bool"))
        client = authenticated_client
        url = f"/api/v1/series/{sid}/metadata-editor"
        headers = csrf(client)
        body = {
            "mode": "library_and_sidecars",
            "edits": {"title": {"action": "set", "value": "My series"}},
        }
        opened = await client.post(url + "/preview", json=body, headers=headers)
        assert opened.status_code == 200, opened.text
        saved = await client.post(
            url + "/write",
            json={**body, "review_key": opened.json()["review_key"]},
            headers=headers,
        )
        assert saved.status_code == 202, saved.text
        await queue.dispatch_next()
        await queue.dispatch_next()
        async with sec_db() as session:
            assert (await session.get(Series, sid)).title == "My series"
        status = (await client.get(url + "/job")).json()
        assert status["job"]["state"] == "COMPLETED", status
        assert json.loads((folder / "series.json").read_text())["name"] == "My series"
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            ci = ET.fromstring(archive.read("ComicInfo.xml"))
            mi = ET.fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("Series") == mi.findtext("Series/Name") == "My series"
            assert not ci.findtext("Summary") and not mi.findtext("Summary")
