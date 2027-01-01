"""Automatic file synchronization must prove existing values before filling gaps."""

import json
from datetime import UTC, date, datetime
from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from sqlalchemy import delete, select

from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.config import SystemConfig
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.metadata_sources import MetadataFetch, MetadataPage, SourceStatus
from pullbox.services import metadata_series_refresh
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_sync import inspect_issue_sync
from pullbox.utilities import router as utilities
from pullbox.utilities.models import UtilityJob, UtilityJobLog
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_metadata_sources_api import csrf, policy
from tests.api.test_series_metadata_propagation import queue as queue
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress
from tests.unit.test_metadata_source_reads import issue_row

pytest_plugins = ["conftest_security"]


@pytest.fixture
def refresh(authenticated_client, queue, monkeypatch):
    async def unchanged(
        session, series_id, *, defer_unverified, link_metron_ids, locg, stepwise=False
    ):
        assert locg is None
        assert defer_unverified and link_metron_ids
        return metadata_series_refresh.SeriesCatalogRefresh(
            await session.get(Series, series_id), ()
        )

    monkeypatch.setattr(metadata_series_refresh, "refresh_series_catalog_from_sources", unchanged)
    monkeypatch.setattr(utilities, "_get_manager", lambda: queue)
    monkeypatch.setattr(utilities, "_schedule_dispatch", lambda manager: None)

    async def run(sid):
        client = authenticated_client
        response = await client.post(f"/api/v1/series/{sid}/refresh", headers=csrf(client))
        assert response.status_code == 200, response.text
        await queue.dispatch_next()
        return (await client.get(f"/api/v1/series/{sid}/metadata-propagation/job")).json()

    return run


@pytest.mark.parametrize(
    "case", ["mixed", "locg_only", "missing_event", "second_issue", "other_parent", "stale"]
)
async def test_standalone_sync_requires_exact_edition_evidence(
    sec_db, sec_user, tmp_path, refresh, case
):
    from pullbox.models.metadata_identity import IssueIdentityEvent
    from pullbox.models.series import SeriesType
    from pullbox.providers.metadata.locg import (
        CatalogIssue,
        CatalogSelection,
        Publication,
        SeriesHit,
    )
    from pullbox.services.locg_series_add import record_edition_identity

    async with prepared(sec_db, tmp_path) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            (await session.get(Series, sid)).series_type = SeriesType.OMNIBUS
            if case in {"locg_only", "other_parent"}:
                await session.execute(delete(SeriesExternalIdentity))
            if case == "locg_only":
                await session.execute(delete(IssueExternalIdentity))
            selection = CatalogSelection(
                SeriesHit(id=100, title="Parent"),
                (CatalogIssue(74, 50, "50-X"),),
                "a" * 64,
                Publication(id=74, title="Example Omnibus HC", slug="example-omnibus-hc"),
            )
            await record_edition_identity(
                session, await session.get(Issue, iid), selection, sec_user.id
            )
            if case == "missing_event":
                await session.execute(delete(IssueIdentityEvent))
            if case == "second_issue":
                session.add(Issue(series_id=sid, issue_number=2, issue_number_text="2"))
            if case == "stale":
                link = await session.scalar(
                    select(IssueExternalIdentity).where(IssueExternalIdentity.external_id == "74")
                )
                link.verification_state = "stale"
        before = path.read_bytes()
        report = await refresh(sid)
        if case in {"mixed", "locg_only"}:
            assert report["counts"] == {"written": 1}, report["targets"]
            with ZipFile(path) as archive:
                assert archive.read("page.jpg") == b"page bytes"
                for doc in ("ComicInfo.xml", "MetronInfo.xml"):
                    assert b"/comic/74/example-omnibus-hc" in archive.read(doc)
            async with sec_db() as session:
                assert not await session.scalar(
                    select(SeriesExternalIdentity).where(
                        SeriesExternalIdentity.identity_namespace == "locg"
                    )
                )
            return
        assert report["counts"] == {"attention": 1}
        assert path.read_bytes() == before
        async with sec_db() as session:
            job = (await session.scalars(select(UtilityJob))).one()
            log = (
                await session.scalars(
                    select(UtilityJobLog).where(
                        UtilityJobLog.job_id == job.id, UtilityJobLog.item_id.is_not(None)
                    )
                )
            ).one()
            assert "Example" in job.display_name
            assert "Example" in log.message and "50-X" in log.message
            assert log.level == "ERROR" and str(tmp_path) not in log.message
            detail = json.loads(log.extra)
            assert (detail["series_id"], detail["issue_id"]) == (sid, iid)
            assert detail["provider_ids"]["locg"] == "74"
            assert detail["error_code"] == (
                "identity_requires_review" if case == "stale" else "parent_identity_missing"
            )


async def test_file_sync_logs_size_limit_separately_from_identity_conflicts(
    sec_db, tmp_path, refresh, monkeypatch
):
    async def tiny_limit(session):
        return 6

    monkeypatch.setattr(
        "pullbox.utilities.executors.file_metadata.get_archive_size_limit_bytes", tiny_limit
    )
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
        before = path.read_bytes()
        report = await refresh(sid)
        assert report["counts"] == {"attention": 1}
        assert path.read_bytes() == before
        async with sec_db() as session:
            log = (
                await session.scalars(
                    select(UtilityJobLog).where(UtilityJobLog.item_id.is_not(None))
                )
            ).one()
            detail = json.loads(log.extra)
            assert detail["error_code"] == "archive_decompressed_size"
            assert detail["phase"] == "files" and detail["action"] == "issue"
            assert detail["run_id"] == log.job_id
            assert detail["limit_bytes"] == 6 and detail["expanded_bytes"] > 6
            assert "6 bytes" in log.message and "50-X" in log.message
            assert "size limit" in json.dumps(report["targets"])


@pytest.mark.parametrize(
    "case", ["repeat", "issue", "replace", "move", "revoke", "limit", "queued", "once"]
)
async def test_remembered_sync_size_follows_only_verified_writes(
    authenticated_client, sec_db, tmp_path, refresh, refresh_issue, queue, monkeypatch, case
):
    client = authenticated_client
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        fid = plan.target.binding.library_file_id
        endpoint = f"/api/v1/series/{sid}/metadata-propagation"
        with ZipFile(path, "a") as archive:
            archive.writestr("extra.jpg", b"x" * 2_097_152)
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            session.add(SystemConfig(key="archive_size_limit_mb", value="1", value_type="int"))
            file = await session.get(LibraryFile, fid)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            file.naming_snapshot = {"original": "keep"}
        report = await refresh(sid)
        assert report["targets"][0]["size_review"]["limit_bytes"] == 1_048_576
        body = {"job_id": report["job"]["id"], "issue_id": iid}
        if case == "repeat":
            body["include_rescan"] = True
        action = "/allow-size-once" if case == "once" else "/allow-size-for-file"
        response = await client.post(endpoint + action, headers=csrf(client), json=body)
        assert response.status_code == 202, response.text
        assert (
            await client.post(endpoint + action, headers=csrf(client), json=body)
        ).status_code == 409
        async with sec_db() as session:
            assert (await session.get(LibraryFile, fid)).naming_snapshot == {"original": "keep"}
        if case == "queued":
            path.write_bytes(path.read_bytes())
        await queue.dispatch_next()
        final = (await client.get(endpoint + "/job")).json()
        async with sec_db() as session:
            file = await session.get(LibraryFile, fid)
            assert file.naming_snapshot["original"] == "keep"
            grant = file.naming_snapshot.get("metadata_sync_size")
            assert bool(grant) == (case not in {"queued", "once"})
            if grant:
                assert (grant.get("scope") == "rescan_sync") == (case == "repeat")
            assert (await session.get(SystemConfig, "archive_size_limit_mb")).value == "1"
        if case == "queued":
            assert final["counts"] == {"attention": 1}
            return
        assert final["counts"] == {"written": 1}, final
        if case == "issue":
            claim = dict(
                identity_namespace="gcd",
                verification_state="verified",
                evidence_kind="user_selection",
            )
            async with sec_db.begin() as session:
                session.add_all(
                    [
                        SeriesExternalIdentity(series_id=sid, external_id="333", **claim),
                        IssueExternalIdentity(issue_id=iid, external_id="987", **claim),
                    ]
                )
            assert await refresh_issue(iid) == "queued"
            await queue.dispatch_next()
            with ZipFile(path) as archive:
                for doc in ("ComicInfo.xml", "MetronInfo.xml"):
                    assert b"https://www.comics.org/issue/987/" in archive.read(doc)
                assert archive.read("page.jpg") == b"page bytes"
            assert await refresh_issue(iid) == "current"
            return
        if case == "move":
            path = path.rename(path.with_name("moved.cbz"))
            async with sec_db.begin() as session:
                file = await session.get(LibraryFile, fid)
                file.file_path = str(path)
                file.file_name = path.name
        if case == "replace":
            import os

            original = path.stat()
            with ZipFile(path) as archive:
                entries = [(i, archive.read(i)) for i in archive.infolist()]
            with ZipFile(path, "w") as archive:
                for entry, data in entries:
                    with archive.open(
                        entry, "w", force_zip64=entry.filename.endswith(".jpg")
                    ) as dest:
                        dest.write(b"PAGE BYTES" if entry.filename == "page.jpg" else data)
            assert path.stat().st_size == original.st_size
            os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
        if case == "limit":
            async with sec_db.begin() as session:
                (await session.get(SystemConfig, "archive_size_limit_mb")).value = "2"
        if case == "revoke":
            page = await client.get(f"/issues/{iid}")
            assert f"syncSizeExemption({iid}, {fid})" in page.text
            assert "Remove exemption" in page.text
            unrelated = await client.delete(
                f"/api/v1/issues/{iid + 1}/metadata-sync/size-exemption/{fid}", headers=csrf(client)
            )
            assert unrelated.status_code == 409
            response = await client.delete(
                f"/api/v1/issues/{iid}/metadata-sync/size-exemption/{fid}", headers=csrf(client)
            )
            assert response.status_code == 204, response.text
            page = await client.get(f"/issues/{iid}")
            assert "Remove exemption" not in page.text
            async with sec_db() as session:
                assert (await session.get(LibraryFile, fid)).naming_snapshot == {"original": "keep"}

        async def update_title(session, series_id, **kwargs):
            series = await session.get(Series, series_id)
            series.title = title
            await session.flush()
            return metadata_series_refresh.SeriesCatalogRefresh(series, ())

        monkeypatch.setattr(
            metadata_series_refresh, "refresh_series_catalog_from_sources", update_title
        )
        for title in ("Updated title", "Another title"):
            before = path.read_bytes()
            report = await refresh(sid)
            if case != "repeat":
                assert report["targets"][0].get("size_review"), report
                assert path.read_bytes() == before
                return
            assert report["counts"] == {"written": 1}, report
            with ZipFile(path) as archive:
                assert archive.read("extra.jpg") == b"x" * 2_097_152
                assert fromstring(archive.read("ComicInfo.xml")).findtext("Series") == title
            async with sec_db() as session:
                assert (await session.get(SystemConfig, "archive_size_limit_mb")).value == "1"
                saved = (await session.get(LibraryFile, fid)).naming_snapshot["metadata_sync_size"]
                assert saved["scope"] == "rescan_sync"
                assert saved["proof"] != grant["proof"]


@pytest.mark.parametrize("case", ["approve", "file", "limit", "queued", "unsafe"])
async def test_allow_size_once_only_for_the_reviewed_sync_target(
    authenticated_client, sec_db, tmp_path, refresh, queue, case
):
    client = authenticated_client
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        endpoint = f"/api/v1/series/{sid}/metadata-propagation"
        with ZipFile(path, "a") as archive:
            archive.writestr("extra.jpg", b"x" * 1_048_576)
            if case == "unsafe":
                archive.writestr("../outside.jpg", b"unsafe")
            size = sum(i.file_size for i in archive.infolist())
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            session.add(SystemConfig(key="archive_size_limit_mb", value="1", value_type="int"))
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            if case == "approve":
                sibling = path.with_name("sibling.cbz")
                with ZipFile(sibling, "w") as archive:
                    archive.writestr("page.jpg", b"y" * 1_048_577)
                    archive.writestr("ComicInfo.xml", "<ComicInfo><Number>51</Number></ComicInfo>")
                other = Issue(series_id=sid, issue_number=51, issue_number_text="51")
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
                        file_size=sibling.stat().st_size,
                        file_format=file.file_format,
                        file_modified_at=datetime.fromtimestamp(sibling.stat().st_mtime, UTC),
                        library_root_id=file.library_root_id,
                        issue_id=other.id,
                    )
                )
                untouched = sibling.read_bytes()
        before = path.read_bytes()
        report = await refresh(sid)
        row = next(row for row in report["targets"] if row["issue_id"] == iid)
        assert path.read_bytes() == before
        body = {"job_id": report["job"]["id"], "issue_id": iid}

        async def allow(**overrides):
            return await client.post(
                endpoint + "/allow-size-once", headers=csrf(client), json=body | overrides
            )

        if case == "unsafe":
            assert not row.get("size_review")
            assert (await allow()).status_code == 409
            return
        assert row.get("size_review") == {"expanded_bytes": size, "limit_bytes": 1_048_576}, row
        assert (await allow(limit_bytes=2**40)).status_code == 422
        assert (await allow(issue_id=iid + 999)).status_code == 409
        if case == "limit":
            async with sec_db.begin() as session:
                (await session.get(SystemConfig, "archive_size_limit_mb")).value = "2"
        if case == "file":
            path.write_bytes(before)
        response = await allow()
        if case in {"limit", "file"}:
            assert response.status_code == 409
            assert path.read_bytes() == before
            return
        assert response.status_code == 202, response.text
        assert (await allow()).status_code == 409
        if case == "queued":
            path.write_bytes(before)
        await queue.dispatch_next()
        final = (await client.get(endpoint + "/job")).json()
        if case == "queued":
            assert final["counts"] == {"attention": 1}
            assert path.read_bytes() == before
            return
        assert final["counts"] == {"written": 1, "attention": 1}, final
        assert sibling.read_bytes() == untouched
        assert (await allow()).status_code == 409
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            assert archive.read("extra.jpg") == b"x" * 1_048_576
            assert {"ComicInfo.xml", "MetronInfo.xml"} <= set(archive.namelist())
        async with sec_db() as session:
            assert (await session.get(SystemConfig, "archive_size_limit_mb")).value == "1"
            child = await session.get(UtilityJob, final["job"]["id"])
            copied_config = json.loads(child.config)
        replay = await client.post(
            "/api/v1/utilities/jobs",
            headers=csrf(client),
            json={"job_type": "file_metadata", "display_name": "Replay", "config": copied_config},
        )
        assert replay.status_code in {400, 422}, replay.status_code
        body["job_id"] = final["job"]["id"]
        assert (await allow()).status_code == 409
        assert (await allow(issue_id=other.id)).status_code == 202
        await queue.dispatch_next()
        assert (await client.get(endpoint + "/job")).json()["counts"] == {"written": 2}


async def test_file_sync_logs_review_fields_without_embedded_values(sec_db, tmp_path, refresh):
    comic = "<ComicInfo><Number>50-X</Number><Summary>Private old value</Summary></ComicInfo>"
    async with prepared(sec_db, tmp_path, comicinfo=comic) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            (await session.get(Issue, iid)).description = "Private new value"
        before = path.read_bytes()
        report = await refresh(sid)
        assert report["counts"] == {"attention": 1}
        assert path.read_bytes() == before
        async with sec_db() as session:
            log = (
                await session.scalars(
                    select(UtilityJobLog).where(UtilityJobLog.item_id.is_not(None))
                )
            ).one()
            assert "Summary" in log.message and "Private" not in log.message + log.extra
            assert json.loads(log.extra)["fields"] == ["issue.description"]


async def test_issue_sync_write_failure_logs_the_target_without_the_private_exception(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from pullbox.utilities.executors import file_metadata

    session = AsyncMock()
    job_id = uuid4().hex
    session.get.return_value.job_id = job_id
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    monkeypatch.setattr(
        file_metadata,
        "write_file_metadata",
        AsyncMock(side_effect=OSError("private path and provider details")),
    )
    result = await file_metadata.FileMetadataExecutor().process_item_async(
        {"id": uuid4().hex},
        {"issue_id": 70, "automatic_pair": True, "review_key": "a" * 64},
        {"factory": factory, "limit": 2000},
    )
    ((level, reason, details),) = result.log_entries
    assert level == "ERROR" and "private" not in reason + str(details)
    assert details["action"] == "issue" and details["issue_id"] == 70
    assert details["phase"] == "files" and details["run_id"] == job_id


@pytest.mark.parametrize(
    ("changed_punctuation", "credit_conflict", "review"),
    [
        (False, False, []),
        (True, False, ["issue.description"]),
        (False, True, ["issue.credits"]),
        (True, True, ["issue.description", "issue.credits"]),
    ],
)
async def test_series_refresh_reconciles_existing_summary_differences_before_validation(
    sec_db, tmp_path, refresh, changed_punctuation, credit_conflict, review
):
    from pullbox.schemas.metadata_credits import MetadataCredit
    from pullbox.services.metadata_credits import write_issue_credits

    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        ci = "Who's here?\n\nMeet the crew."
        mi = "Who\u2019s here" + ("." if changed_punctuation else "?") + "\n\nMeet the crew."
        with ZipFile(staged.path) as original, ZipFile(path, "w") as archive:
            archive.writestr("page.jpg", original.read("page.jpg"))
            for name, text in (("ComicInfo.xml", ci), ("MetronInfo.xml", mi)):
                writer = (
                    "<Writer>File writer</Writer>"
                    if credit_conflict and name == "ComicInfo.xml"
                    else ""
                )
                end = f"</{name[:-4]}>".encode()
                archive.writestr(
                    name,
                    original.read(name).replace(
                        end, f"{writer}<Summary>{text}</Summary>".encode() + end
                    ),
                )
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            if credit_conflict:
                credits = (MetadataCredit(name="Library writer", role="writer"),)
                await write_issue_credits(session, {iid: credits})
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        before = path.read_bytes(), path.stat().st_mtime_ns
        report = await refresh(sid)
        if review:
            assert report["counts"] == {"attention": 1}, report["targets"]
            assert (path.read_bytes(), path.stat().st_mtime_ns) == before
            async with sec_db() as session:
                assert (await session.get(Issue, iid)).description is None
                log = (
                    await session.scalars(
                        select(UtilityJobLog).where(UtilityJobLog.item_id.is_not(None))
                    )
                ).one()
                assert log.level == "WARNING" and "Meet the crew" not in log.message + log.extra
                assert sorted(json.loads(log.extra)["fields"]) == sorted(review)
            return
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            for name in ("ComicInfo.xml", "MetronInfo.xml"):
                assert fromstring(archive.read(name)).findtext("Summary") == mi
        async with sec_db() as session:
            assert (await session.get(Issue, iid)).description == mi
        assert (await refresh(sid))["counts"] == {"current": 1}


@pytest.mark.parametrize("existing", ["", "CoverArtist", "Colorist"])
async def test_refresh_projects_cover_colors_without_changing_library_or_interior(
    sec_db, tmp_path, refresh, existing
):
    from pullbox.schemas.metadata_credits import MetadataCredit
    from pullbox.services.metadata_credits import read_issue_credits, write_issue_credits

    billing = f"<{existing}>Rae</{existing}>" if existing else ""
    comic = f"<ComicInfo><Number>50-X</Number>{billing}</ComicInfo>"
    async with prepared(sec_db, tmp_path, comicinfo=comic) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        credits = (MetadataCredit(name="Rae", role="cover colorist"),)
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            await write_issue_credits(session, {iid: credits})
        before = path.read_bytes(), path.stat().st_mtime_ns
        report = await refresh(sid)
        if existing == "Colorist":
            assert report["counts"] == {"attention": 1}, report["targets"]
            assert (path.read_bytes(), path.stat().st_mtime_ns) == before
            return
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("CoverArtist") == "Rae" and ci.find("Colorist") is None
            assert mi.findtext("Credits/Credit/Creator") == "Rae"
            assert [n.text for n in mi.findall("Credits/Credit/Roles/Role")] == ["Cover"]
        saved = path.read_bytes(), path.stat().st_mtime_ns
        assert (await refresh(sid))["counts"] == {"current": 1}
        assert (path.read_bytes(), path.stat().st_mtime_ns) == saved
        async with sec_db() as session:
            assert (await read_issue_credits(session, [iid]))[iid] == credits


@pytest.mark.parametrize(
    ("library", "ci", "mi", "expected"),
    [
        (None, "GO!Next one.And now...Plus", "GO! Next one. And now... Plus", "MetronInfo.xml"),
        (None, "A curse...\n\nbut why?", "A curse...but why?", "ComicInfo.xml"),
        ("His power.NEXT", "His power.NEXT", "His power.\n\nNEXT", "MetronInfo.xml"),
        (None, "She's here.", "She\u2019s here.", "MetronInfo.xml"),
        (None, "He's gone...Next!", "He\u2019s gone\u2026\n\nNext!", "MetronInfo.xml"),
        (None, "MINISERIES FINALESunset.", "Sunset.", "optional"),
        ("My wording.", "His power.NEXT", "His power.\n\nNEXT", None),
        (None, "His power?NEXT", "His power.\n\nNEXT", None),
        (None, "Story " * 90 + "End!Next", "Story " * 90 + "End! Last", None),
    ],
)
async def test_summary_sync_preserves_an_existing_text_and_its_paragraphs(
    sec_db, tmp_path, library, ci, mi, expected
):
    from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
    from pullbox.services.metadata_sync import pair_review_reason

    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        texts = {"ComicInfo.xml": ci, "MetronInfo.xml": mi}
        with ZipFile(staged.path) as original, ZipFile(path, "w") as archive:
            archive.writestr("page.jpg", original.read("page.jpg"))
            for name, summary in texts.items():
                end = f"</{name[:-4]}>".encode()
                archive.writestr(
                    name,
                    original.read(name).replace(
                        end, f"<Summary>{summary}</Summary>".encode() + end
                    ),
                )
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            (await session.get(Issue, iid)).description = library
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        original_bytes = path.read_bytes()
        async with sec_db() as session:
            editor = await inspect_issue_sync(session, iid)
            pair = await prepare_file_metadata(
                session, iid, automatic_pair=True, check_catalog_count=True
            )
            if expected == "optional":
                for preview in (editor.preview, pair.preview):
                    assert preview.optional_summary.summary_cleanup.notes == "MINISERIES FINALE"
                    assert not preview.conflicts and preview.ready
                    assert not any("Summary" in c.field for c in preview.changes)
                assert pair.issue.values.description == library
                assert path.read_bytes() == original_bytes
                return
            conflict = next(c for c in editor.preview.conflicts if c.key == "issue.description")
            assert not editor.preview.optional_summary and not pair.preview.optional_summary
            assert conflict.fill_source == expected
            if not expected:
                assert pair_review_reason(pair)
                assert path.read_bytes() == original_bytes
                return
            assert pair.issue.values.description == texts[expected]
            origin = next(o for o in pair.issue.origins if o.field == "description")
            assert origin.embedded_documents == (expected,) and not origin.user_override
            assert pair_review_reason(pair) is None, pair.preview.changes
        await write_file_metadata(
            sec_db,
            iid,
            pair.preview.review_key,
            uuid4(),
            limit=1000000,
            automatic_pair=True,
            check_control=no_control,
            progress=no_progress,
        )
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            for name in texts:
                assert fromstring(archive.read(name)).findtext("Summary") == texts[expected]
        async with sec_db() as session:
            assert (await session.get(Issue, iid)).description == texts[expected]
            again = await inspect_issue_sync(session, iid)
            assert again.preview.unchanged and not again.preview.conflicts
            assert "description" not in again.target.binding.metadata.issues[0].overrides


async def test_format_corrections_require_two_documents_and_an_unprotected_series(sec_db, tmp_path):
    from dataclasses import replace

    from pullbox.services.issue_file_metadata import (
        equivalent_format_change,
        preserve_edition_format,
    )

    async with prepared(sec_db, tmp_path) as (_, _, plan):
        state = plan.target.binding.metadata
        for check, kind, ci, mi in (
            (equivalent_format_change, "standard", "Series", "Single Issue"),
            (equivalent_format_change, "tpb", "TPB", "Trade Paperback"),
            (preserve_edition_format, "standard", "Limited Series", "Limited Series"),
        ):
            values = state.series.values.model_copy(update={"series_type": kind})
            series = replace(state.series, values=values)
            bound = replace(state, series=series)
            assert check(bound, ci, mi)
            assert not check(bound, ci, None)
            assert not check(bound, ci, "Hardcover")
            assert not check(bound, "Unrecognized", mi)
            for field in ("series_type", "archive_format"):
                locked = replace(series, overrides=frozenset({field}))
                assert not check(replace(state, series=locked), ci, mi)
            explicit = replace(
                series, values=values.model_copy(update={"archive_format": "Hardcover"})
            )
            assert not check(replace(state, series=explicit), ci, mi)


@pytest.mark.parametrize("label", ["Limited Series", "Digital Chapter"])
async def test_automatic_pair_keeps_agreed_edition_and_unrelated_conflicts(sec_db, tmp_path, label):
    from pullbox.services.issue_file_metadata import prepare_file_metadata
    from tests.integration.metadata_identity.test_issue_tag_editor import source

    async with prepared(sec_db, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
        for disagreement in (False, True):
            await source(
                sec_db,
                plan,
                path,
                "",
                "",
                ci_extra=f"<Format>{label}</Format>"
                + ("<Summary>A</Summary>" if disagreement else ""),
                mi_extra="<Summary>B</Summary>" if disagreement else "",
                series_extra=f"<Format>{label}</Format>",
            )
            before = path.read_bytes()
            async with sec_db() as session:
                editor = await inspect_issue_sync(session, iid)
                pair = await prepare_file_metadata(session, iid, automatic_pair=True)
                for item in (editor, pair):
                    assert [c.key for c in item.preview.conflicts] == (
                        ["issue.description"] if disagreement else []
                    )
                    assert item.preview.ready == (not disagreement)
                    assert item.series.values.series_type == "standard"
                    assert item.series.values.archive_format == label
                    assert not any("Format" in c.field for c in item.preview.changes)
                strict = await prepare_file_metadata(session, iid)
                assert any(c.key == "series.series_type" for c in strict.preview.conflicts)
            assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("alias", "canonical", "label"),
    [
        ("TPB", "tpb", "Trade Paperback"),
        ("Trade Paper Back", "tpb", "Trade Paperback"),
        ("One Shot", "one_shot", "One-Shot"),
    ],
)
async def test_format_aliases_compare_only_against_the_same_edition(
    sec_db, tmp_path, alias, canonical, label
):
    from pullbox.models.series import SeriesType
    from pullbox.services.issue_file_metadata import prepare_file_metadata
    from pullbox.services.metadata_sync import safe_sync_correction
    from tests.integration.metadata_identity.test_issue_tag_editor import source

    async with prepared(sec_db, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        sid = plan.target.binding.metadata.series.local_id
        await source(
            sec_db,
            plan,
            path,
            "",
            "",
            ci_extra=f"<Format>{alias}</Format>",
            series_extra=f"<Format>{label}</Format>",
        )
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            (await session.get(Series, sid)).series_type = SeriesType(canonical)
        before = path.read_bytes()
        async with sec_db() as session:
            editor = await inspect_issue_sync(session, iid)
            pair = await prepare_file_metadata(session, iid, automatic_pair=True)
            series = await prepare_file_metadata(
                session, iid, propagation_fields=frozenset({"format"})
            )
            for item in (editor, pair, series):
                assert item.preview.ready and not item.preview.conflicts
                changes = [c for c in item.preview.changes if "Format" in c.field]
                assert [(c.before, c.after) for c in changes] == [(alias, label)]
                assert safe_sync_correction(item, changes[0])
        assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("ci", "mi", "library", "expected"),
    [
        ("TPB", "Trade Paperback", "hardcover", "Trade Paperback"),
        ("TPB", "Trade Paperback", "volume", "Trade Paperback"),
        ("Trade Paper Back", None, "omnibus", "Trade Paperback"),
        ("One Shot", "One-Shot", "standard", "One-Shot"),
        ("Limited Series", "Single Issue", "standard", "Limited Series"),
    ],
)
async def test_format_conflict_allows_explicit_file_choice_without_reclassifying_series(
    sec_db, tmp_path, ci, mi, library, expected
):
    from pullbox.models.series import SeriesType
    from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
    from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
    from pullbox.services.issue_metadata_editor import issue_library_revision
    from tests.integration.metadata_identity.test_issue_tag_editor import source

    async with prepared(sec_db, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        sid = plan.target.binding.metadata.series.local_id
        await source(
            sec_db,
            plan,
            path,
            "",
            "",
            ci_extra=f"<Format>{ci}</Format>",
            series_extra=f"<Format>{mi}</Format>" if mi else "",
        )
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            (await session.get(Series, sid)).series_type = SeriesType(library)
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            auto = await prepare_file_metadata(session, iid, automatic_pair=True)
            for item in (opened, auto):
                assert not item.preview.ready
                assert [c.key for c in item.preview.conflicts] == ["series.series_type"]
            draft = ManagedIssueReview.model_validate(
                dict(
                    library_revision=issue_library_revision(opened.target.binding.metadata),
                    file_revision=opened.preview.editor_file_revision,
                    series_choices={"series.series_type": "ComicInfo.xml"},
                    edits={},
                )
            )
            selected = await prepare_file_metadata(session, iid, editor=draft)
            assert selected.preview.ready
        assert path.read_bytes() == before
        await write_file_metadata(
            sec_db,
            iid,
            selected.preview.review_key,
            uuid4(),
            limit=1000000,
            editor=draft,
            check_control=no_control,
            progress=no_progress,
        )
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            assert fromstring(archive.read("ComicInfo.xml")).findtext("Format") == expected
            assert fromstring(archive.read("MetronInfo.xml")).findtext("Series/Format") == expected
        async with sec_db() as session:
            assert (await session.get(Series, sid)).series_type == SeriesType(library)


@pytest.mark.parametrize(
    ("comicinfo", "metron"),
    [
        ("Superhero", [("Super-Hero", "10")]),
        ("Sci-Fi, Nonfiction", [("non-fiction", "12"), ("Science Fiction", "14")]),
        ("Horror,Humor,Superhero", [("Horror", "5"), ("Humor", "6"), ("Super-Hero", "10")]),
        ("Horror,Crime", [("Crime", "13"), ("Horror", "5")]),
    ],
)
async def test_equivalent_genres_keep_both_native_lists_during_issue_sync(
    sec_db, tmp_path, comicinfo, metron
):
    from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
    from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
    from pullbox.services.issue_metadata_editor import issue_library_revision
    from tests.integration.metadata_identity.test_issue_tag_editor import source

    async with prepared(sec_db, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        nodes = "".join(f'<Genre id="{ref}">{name}</Genre>' for name, ref in metron)
        await source(
            sec_db,
            plan,
            path,
            "",
            "",
            ci_extra=f"<Genre>{comicinfo}</Genre>",
            mi_extra=f"<Genres>{nodes}</Genres>",
        )
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            auto = await prepare_file_metadata(session, iid, automatic_pair=True)
            for result in (opened, auto):
                assert result.preview.ready, result.preview.conflicts
                assert not any("Genre" in c.field for c in result.preview.changes)
            strict = await prepare_file_metadata(session, iid)
            assert any(c.key == "xml.Genre" for c in strict.preview.conflicts)
            draft = ManagedIssueReview.model_validate(
                dict(
                    library_revision=issue_library_revision(opened.target.binding.metadata),
                    file_revision=opened.preview.editor_file_revision,
                    edits={"title": dict(source="custom", value="A new title", protect=False)},
                )
            )
            reviewed = await prepare_file_metadata(session, iid, editor=draft)
            assert reviewed.preview.ready and not reviewed.preview.conflicts
        assert path.read_bytes() == before
        await write_file_metadata(
            sec_db,
            iid,
            reviewed.preview.review_key,
            uuid4(),
            limit=1000000,
            editor=draft,
            check_control=no_control,
            progress=no_progress,
        )
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            left = fromstring(archive.read("ComicInfo.xml"))
            right = fromstring(archive.read("MetronInfo.xml"))
            assert left.findtext("Title") == "A new title"
            assert left.findtext("Genre") == comicinfo
            assert [(n.text, n.get("id")) for n in right.findall("Genres/Genre")] == metron
        async with sec_db() as session:
            again = await inspect_issue_sync(session, iid)
            assert again.preview.unchanged and not again.preview.conflicts
            assert not again.target.binding.metadata.issues[0].values.genres
            series = await prepare_file_metadata(
                session, iid, propagation_fields=frozenset({"title"})
            )
            assert series.preview.ready and not any(
                "Genre" in c.field for c in series.preview.changes
            )


@pytest.mark.parametrize(
    ("ci", "mi", "saved"),
    [
        ("Crime, Horror", ("Crime",), None),
        ("Horror,Crime", ("Crime", "Horror", "Horror"), None),
        ("Superhero,Super-Hero", ("Super-Hero",), None),
        ("Super Hero", ("Super-Hero",), None),
        ("Horror,,Crime", ("Crime", "Horror"), None),
        ("Superhero", ("Super-Hero",), {"source": "clear", "protect": True}),
        ("Superhero", ("Super-Hero",), {"source": "custom", "value": "Mystery", "protect": False}),
    ],
)
async def test_unsafe_genre_comparisons_still_require_review(sec_db, tmp_path, ci, mi, saved):
    from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
    from pullbox.services.issue_library_editor import library_read, save_issue_library
    from tests.integration.metadata_identity.test_issue_tag_editor import source

    async with prepared(sec_db, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        nodes = "".join(f"<Genre>{name}</Genre>" for name in mi)
        await source(
            sec_db,
            plan,
            path,
            "",
            "",
            ci_extra=f"<Genre>{ci}</Genre>",
            mi_extra=f"<Genres>{nodes}</Genres>",
        )
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            if saved:
                revision = library_read(await issue_editor_state(session, iid)).revision
                await save_issue_library(
                    session,
                    iid,
                    IssueMetadataEditorReview.model_validate(
                        {"library_revision": revision, "edits": {"genres": saved}}
                    ),
                )
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert not opened.preview.ready
            assert any(c.key == "xml.Genre" and not c.fill_source for c in opened.preview.conflicts)
        assert path.read_bytes() == before


async def test_duplicate_characters_fill_once_in_source_order(sec_db, tmp_path):
    from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
    from pullbox.services.metadata_sync import pair_review_reason

    async with prepared(sec_db, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        with ZipFile(path, "w") as archive:
            archive.writestr("page.jpg", b"page bytes")
            archive.writestr(
                "ComicInfo.xml",
                "<ComicInfo><Number>50-X</Number>"
                "<Characters>Taro, Emiko, Usama, Usama</Characters></ComicInfo>",
            )
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        async with sec_db() as session:
            initial = await inspect_issue_sync(session, iid)
            fill = next(c for c in initial.preview.conflicts if c.label == "Characters")
            assert fill.fill_source == "ComicInfo.xml"
            pair = await prepare_file_metadata(session, iid, automatic_pair=True)
            assert pair.issue.values.characters == ("Taro", "Emiko", "Usama")
            assert pair_review_reason(pair) is None, pair.preview.changes
        await write_file_metadata(
            sec_db,
            iid,
            pair.preview.review_key,
            uuid4(),
            limit=1000000,
            automatic_pair=True,
            check_control=no_control,
            progress=no_progress,
        )
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            ci, mi = (fromstring(archive.read(doc)) for doc in ("ComicInfo.xml", "MetronInfo.xml"))
            assert ci.findtext("Characters") == "Taro, Emiko, Usama"
            assert [n.text for n in mi.findall("Characters/Character")] == [
                "Taro",
                "Emiko",
                "Usama",
            ]
        async with sec_db() as session:
            state = await issue_editor_state(session, iid)
            member = state.issues[0]
            assert member.values.characters == ("Taro", "Emiko", "Usama")
            assert "characters" not in member.overrides
            origin = next(o for o in member.baseline.origins if o.field == "characters")
            assert origin.embedded_documents == ("ComicInfo.xml",)
            again = await inspect_issue_sync(session, iid)
            assert again.preview.unchanged and not again.preview.conflicts


@pytest.mark.parametrize(
    ("field", "text", "other", "suggestion"),
    [
        (
            "Locations",
            "Cheyenne Mountain, Colorado, Denver, Colorado",
            "",
            "Cheyenne Mountain\nColorado\nDenver",
        ),
        ("Locations", "Memphis, Tennessee, Tennessee", '<Location id="8">Memphis</Location>', None),
        ("Characters", "Usama, Usama", '<Character id="9">Usama</Character>', None),
        ("Characters", "Usama, USAMA", "", None),
        ("Characters", "Taro,,Usama, Usama", "", None),
    ],
)
async def test_repeated_labels_needing_review_are_not_auto_written(
    sec_db, tmp_path, field, text, other, suggestion
):
    from pullbox.services.issue_file_metadata import prepare_file_metadata
    from pullbox.services.metadata_sync import pair_review_reason
    from tests.integration.metadata_identity.test_issue_tag_editor import source

    async with prepared(sec_db, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        await source(
            sec_db,
            plan,
            path,
            "",
            "",
            ci_extra=f"<{field}>{text}</{field}>",
            mi_extra=f"<{field}>{other}</{field}>" if other else "",
        )
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            conflict = next(c for c in opened.preview.conflicts if c.key == "xml." + field)
            assert not conflict.fill_source and not conflict.selected
            assert conflict.combined_value == suggestion
            if suggestion:
                assert text in conflict.note
            pair = await prepare_file_metadata(session, iid, automatic_pair=True)
            assert not pair.preview.ready
            assert pair_review_reason(pair)
            assert "issue.characters" not in pair.comicinfo_corrections
        assert path.read_bytes() == before


@pytest.mark.parametrize("saved", ["Another character", None])
async def test_duplicate_characters_respect_existing_value_or_locked_blank(sec_db, tmp_path, saved):
    from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
    from pullbox.services.archive_metadata_preservation import ArchiveMetadataRenderError
    from pullbox.services.issue_file_metadata import prepare_file_metadata
    from pullbox.services.issue_library_editor import library_read, save_issue_library
    from pullbox.services.metadata_sync import pair_review_reason
    from tests.integration.metadata_identity.test_issue_tag_editor import source

    async with prepared(sec_db, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        await source(sec_db, plan, path, "", "", ci_extra="<Characters>Usama, Usama</Characters>")
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            revision = library_read(await issue_editor_state(session, iid)).revision
            edit = (
                {"source": "custom", "value": saved, "protect": False}
                if saved
                else {"source": "clear", "protect": True}
            )
            await save_issue_library(
                session,
                iid,
                IssueMetadataEditorReview.model_validate(
                    {"library_revision": revision, "edits": {"characters": edit}}
                ),
            )
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            row = next(c for c in opened.preview.conflicts if c.key == "xml.Characters")
            assert not row.fill_source
            if saved is None:
                with pytest.raises(ArchiveMetadataRenderError, match="label_override_changed"):
                    await prepare_file_metadata(session, iid, automatic_pair=True)
                return
            pair = await prepare_file_metadata(session, iid, automatic_pair=True)
            assert "issue.characters" not in pair.comicinfo_corrections
            assert pair_review_reason(pair)


@pytest.mark.parametrize("kind", ["heading", "covers", "tagger", "cvdb"])
async def test_summary_cleanup_requires_review_and_keeps_supplements(sec_db, tmp_path, kind):
    from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
    from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
    from pullbox.services.issue_metadata_editor import issue_library_revision
    from tests.integration.metadata_identity.test_issue_tag_editor import source

    async with prepared(sec_db, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        url = "https://comicvine.gamespot.com/example/4000-301/"
        summary = "First!\n\nLast."
        ci = "First!Last."
        mi = summary
        if kind == "heading":
            extra = "MINISERIES FINALE"
            ci = extra + ci
        elif kind == "covers":
            extra = (
                "List of covers and their creators:CoverCover NamesCreator(s)"
                "Sidebar LocationACover AJean1"
            )
            ci += extra
        else:
            extra = (
                "Tagged with the example fork of ComicTagger 1.3.5 using info from "
                "Comic Vine on 2024-01-21 00:41:34.  [Issue ID 301]"
            )
            marker = extra.replace("Issue ID ", "CVDB") if kind == "cvdb" else extra
            mi += "\n\n" + marker + "\n\n" + url
        await source(
            sec_db,
            plan,
            path,
            "",
            "",
            ci_extra=f"<Summary>{ci}</Summary><Notes>[cv_vol_id:300]</Notes><Web>{url}</Web>",
            mi_extra=(
                f"<Summary>{mi}</Summary><Notes>Existing note.</Notes>"
                f'<URLs><URL primary="true">{url}</URL></URLs>'
            ),
        )
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            sid = plan.target.binding.metadata.series.local_id
            claim = dict(
                identity_namespace="comicvine",
                verification_state="verified",
                evidence_kind="provider_result",
            )
            session.add(SeriesExternalIdentity(series_id=sid, external_id="300", **claim))
            session.add(IssueExternalIdentity(issue_id=iid, external_id="301", **claim))
            (await session.get(Series, sid)).comicvine_id = 300
            (await session.get(Issue, iid)).comicvine_id = 301
        original = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            auto = await prepare_file_metadata(session, iid, automatic_pair=True)
            for preview in (opened.preview, auto.preview):
                assert not any(c.key == "issue.description" for c in preview.conflicts)
                assert preview.optional_summary
                assert not any("Summary" in change.field for change in preview.changes)
            row = opened.preview.optional_summary
            assert not row.selected and not row.fill_source
            suggestion = row.summary_cleanup
            assert suggestion and suggestion.summary == summary
            assert suggestion.notes == "Existing note.\n\n" + extra
            assert suggestion.retained_url == (url if kind in {"tagger", "cvdb"} else None)
            assert auto.preview.optional_summary.summary_cleanup == suggestion
            draft = ManagedIssueReview.model_validate(
                dict(
                    library_revision=issue_library_revision(opened.target.binding.metadata),
                    file_revision=opened.preview.editor_file_revision,
                    edits={
                        "description": dict(
                            source="custom", value=suggestion.summary, protect=False
                        ),
                        "notes": dict(source="custom", value=suggestion.notes, protect=False),
                    },
                )
            )
            reviewed = await prepare_file_metadata(session, iid, editor=draft)
            assert reviewed.preview.ready
        assert path.read_bytes() == original
        await write_file_metadata(
            sec_db,
            iid,
            reviewed.preview.review_key,
            uuid4(),
            limit=1000000,
            editor=draft,
            check_control=no_control,
            progress=no_progress,
        )
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            left = fromstring(archive.read("ComicInfo.xml"))
            right = fromstring(archive.read("MetronInfo.xml"))
            assert left.findtext("Summary") == right.findtext("Summary") == summary
            assert left.findtext("Notes") == suggestion.notes + " [cv_vol_id:300] [cv_issue_id:301]"
            assert right.findtext("Notes") == suggestion.notes
            assert left.findtext("Web") == right.findtext("URLs/URL") == url
        async with sec_db() as session:
            issue = await session.get(Issue, iid)
            assert issue.description == summary and issue.notes == suggestion.notes
            assert not (await inspect_issue_sync(session, iid)).preview.conflicts


@pytest.mark.parametrize("automatic", [False, True])
async def test_unrelated_edit_preserves_both_summaries_until_cleanup(sec_db, tmp_path, automatic):
    from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
    from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
    from pullbox.services.issue_metadata_editor import issue_library_revision
    from pullbox.services.metadata_sync import pair_review_reason

    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        left, right = "MINISERIES FINALEThe ending.", "The ending."
        with ZipFile(staged.path) as source, ZipFile(path, "w") as output:
            output.writestr("page.jpg", source.read("page.jpg"))
            for tag, text in (("ComicInfo", left), ("MetronInfo", right)):
                name = f"{tag}.xml"
                end = f"</{tag}>".encode()
                xml = source.read(name).replace(b"<PageCount>1</PageCount>", b"")
                output.writestr(
                    name,
                    xml.replace(
                        end, f"<Summary>{text}</Summary><PageCount>2</PageCount>".encode() + end
                    ),
                )
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            before = (await session.get(Issue, iid)).description
            review = ManagedIssueReview.model_validate(
                dict(
                    library_revision=issue_library_revision(opened.target.binding.metadata),
                    file_revision=opened.preview.editor_file_revision,
                    edits={"title": dict(source="custom", value="A separate edit", protect=False)},
                )
            )
            if automatic:
                review = None
            result = await prepare_file_metadata(
                session, iid, editor=review, automatic_pair=automatic
            )
            assert result.preview.ready and result.preview.optional_summary
            assert result.issue.values.description == before
            assert result.preserved_summaries == (left, right)
            if automatic:
                assert pair_review_reason(result) is None, result.preview.changes
            else:
                assert any(
                    change.field == "ComicInfo/Title[1]" for change in result.preview.changes
                )
        await write_file_metadata(
            sec_db,
            iid,
            result.preview.review_key,
            uuid4(),
            limit=1000000,
            editor=review,
            automatic_pair=automatic,
            check_control=no_control,
            progress=no_progress,
        )
        with ZipFile(path) as output:
            ci = fromstring(output.read("ComicInfo.xml"))
            mi = fromstring(output.read("MetronInfo.xml"))
            if not automatic:
                assert ci.findtext("Title") == "A separate edit"
            assert ci.findtext("PageCount") == mi.findtext("PageCount") == "1"
            assert (ci.findtext("Summary"), mi.findtext("Summary")) == (left, right)
            assert "FINALE" not in (ci.findtext("Notes") or "") + (mi.findtext("Notes") or "")
        async with sec_db() as session:
            assert (await session.get(Issue, iid)).description == before
            again = await inspect_issue_sync(session, iid)
            assert again.preview.ready and again.preview.optional_summary


@pytest.mark.parametrize("value", [None, "His power.NEXT"])
async def test_summary_formatting_does_not_override_a_lock(sec_db, tmp_path, value):
    from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
    from pullbox.services.issue_file_metadata import prepare_file_metadata
    from pullbox.services.issue_library_editor import library_read, save_issue_library
    from tests.integration.metadata_identity.test_issue_tag_editor import source

    async with prepared(sec_db, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        await source(
            sec_db,
            plan,
            path,
            "",
            "",
            ci_extra="<Summary>His power.NEXT</Summary>",
            mi_extra="<Summary>His power.\n\nNEXT</Summary>",
        )
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            await session.flush()
            revision = library_read(await issue_editor_state(session, iid)).revision
            edit = {"source": "custom", "value": value} if value else {"source": "clear"}
            await save_issue_library(
                session,
                iid,
                IssueMetadataEditorReview.model_validate(
                    {
                        "library_revision": revision,
                        "edits": {"description": {**edit, "protect": True}},
                    }
                ),
            )
        async with sec_db() as session:
            for view in (
                await inspect_issue_sync(session, iid),
                await prepare_file_metadata(session, iid, automatic_pair=True),
            ):
                assert any(
                    c.key == "issue.description" and not c.fill_source
                    for c in view.preview.conflicts
                )


@pytest.mark.parametrize(
    "case", ["matching", "lowercase_only", "paired", "different_writer", "different_number"]
)
async def test_refresh_reconciles_only_lossless_comicinfo_aliases(sec_db, tmp_path, refresh, case):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        writer = "Different Writer" if case == "different_writer" else "Ryan North"
        number = "50" if case == "different_number" else "50-X"
        fields = f"<Issue>{number}</Issue>"
        if case != "paired":
            fields += f"<writer>{writer}</writer>"
            if case != "lowercase_only":
                fields += "<Writer>Ryan North</Writer>"
        with ZipFile(staged.path) as source, ZipFile(path, "w") as archive:
            archive.writestr("page.jpg", source.read("page.jpg"))
            if case == "paired":
                archive.writestr("MetronInfo.xml", source.read("MetronInfo.xml"))
            ci = source.read("ComicInfo.xml")
            archive.writestr(
                "ComicInfo.xml", ci.replace(b"</ComicInfo>", fields.encode() + b"</ComicInfo>")
            )
        async with sec_db.begin() as session:
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
        before = path.read_bytes(), path.stat().st_mtime_ns
        report = await refresh(sid)
        if case.startswith("different"):
            assert report["counts"] == {"attention": 1}, report["targets"]
            assert (path.read_bytes(), path.stat().st_mtime_ns) == before
            return
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as result:
            assert result.read("page.jpg") == b"page bytes"
            ci_root = fromstring(result.read("ComicInfo.xml"))
            mi_root = fromstring(result.read("MetronInfo.xml"))
            assert ci_root.findall("Issue") == ci_root.findall("writer") == []
            assert [n.text for n in ci_root.findall("Number")] == ["50-X"]
            assert mi_root.findtext("Number") == "50-X"
            if case != "paired":
                assert [n.text for n in ci_root.findall("Writer")] == ["Ryan North"]
                assert mi_root.findtext("Credits/Credit/Creator") == "Ryan North"
        done = path.read_bytes(), path.stat().st_mtime_ns
        assert (await refresh(sid))["counts"] == {"current": 1}
        assert (path.read_bytes(), path.stat().st_mtime_ns) == done


@pytest.mark.parametrize(
    "publisher,publisher_id,alias",
    [("Image Comics", "4", True), ("Skybound", "18", False), ("Image Comics", "18", False)],
)
async def test_metron_series_volume_and_image_alias(
    sec_db, tmp_path, refresh, publisher, publisher_id, alias
):
    from pullbox.models.publisher import Publisher
    from pullbox.services.issue_file_metadata import prepare_file_metadata

    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        with ZipFile(staged.path) as source, ZipFile(path, "w") as archive:
            archive.writestr("page.jpg", source.read("page.jpg"))
            archive.writestr(
                "ComicInfo.xml",
                source.read("ComicInfo.xml").replace(
                    b"</ComicInfo>",
                    b"<Publisher>Image</Publisher><Volume>1992</Volume></ComicInfo>",
                ),
            )
            archive.writestr(
                "MetronInfo.xml",
                source.read("MetronInfo.xml").replace(
                    b"</Series>",
                    b"<Volume>1</Volume></Series>"
                    + f'<Publisher id="{publisher_id}"><Name>{publisher}</Name>'.encode()
                    + b"</Publisher>",
                ),
            )
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            parent = Publisher(name="Image")
            session.add(parent)
            await session.flush()
            (await session.get(Series, sid)).publisher_id = parent.id
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        original = path.read_bytes()
        async with sec_db() as session:
            editor = await inspect_issue_sync(session, iid)
            pair = await prepare_file_metadata(session, iid, automatic_pair=True)
            for view in (editor, pair):
                assert view.series.values.volume == "1"
                assert {c.key for c in view.preview.conflicts} == (
                    set() if alias else {"series.publisher"}
                )
            if alias:
                assert editor.series.values.publisher == "Image Comics"
                assert editor.preview.ready
        assert path.read_bytes() == original
        result = await refresh(sid)
        if not alias:
            assert result["counts"] == {"attention": 1}
            assert path.read_bytes() == original
            return
        assert result["counts"] == {"written": 1}, result["targets"]
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("Publisher") == mi.findtext("Publisher/Name") == "Image Comics"
            assert mi.find("Publisher").get("id") == "4"
            assert ci.findtext("Volume") == "1992"
            assert mi.findtext("Series/Volume") == "1"
            assert archive.read("page.jpg") == b"page bytes"
        async with sec_db() as session:
            again = await inspect_issue_sync(session, iid)
            assert not again.preview.conflicts
            assert again.target.binding.metadata.series.values.publisher == "Image"
            assert again.target.binding.metadata.series.values.volume is None
        assert (await refresh(sid))["counts"] == {"current": 1}


@pytest.mark.parametrize(
    "library,embedded,paired,expected,variant",
    [
        ("Marvel Comics", "Marvel", False, True, ""),
        ("Marvel Comics", "Marvel", True, True, ""),
        ("BOOM! Studios", "Boom! Studios", False, True, ""),
        ("Image Comics", "Image", True, True, ""),
        ("Example Press", "EP", True, True, ""),
        ("Image Comics", "Skybound", False, False, ""),
        ("DC Comics", "DC Comics - Vertigo", True, False, ""),
        ("Marvel Comics", "Marvel", True, True, "separator"),
        ("Marvel Comics", "Marvel", False, False, "separator"),
        ("Marvel Comics", "Marvel", True, False, "publisher_id"),
        ("Marvel Comics", "Marvel", True, False, "locked"),
    ],
)
async def test_publisher_registry_applies_to_both_sync_paths(
    sec_db, tmp_path, refresh, library, embedded, paired, expected, variant
):
    from pullbox.models.publisher import Publisher
    from pullbox.schemas.metadata_snapshot import FieldOrigin, field_domain
    from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
    from pullbox.services.publisher_registry import ALIAS_KEY

    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        title = "Example: One" if variant == "separator" else "Example"
        xml_title = title.replace(": ", " - ")
        attributes = ' id="18"' if variant == "publisher_id" else ""
        with ZipFile(staged.path) as source, ZipFile(path, "w") as archive:
            archive.writestr("page.jpg", source.read("page.jpg"))
            archive.writestr(
                "ComicInfo.xml",
                source.read("ComicInfo.xml")
                .replace(b">Example<", f">{xml_title}<".encode())
                .replace(
                    b"</ComicInfo>", f"<Publisher>{embedded}</Publisher></ComicInfo>".encode()
                ),
            )
            if paired:
                publisher = f"<Publisher{attributes}><Name>{embedded}</Name></Publisher>"
                archive.writestr(
                    "MetronInfo.xml",
                    source.read("MetronInfo.xml")
                    .replace(b"<Name>Example</Name>", f"<Name>{xml_title}</Name>".encode())
                    .replace(b"</Series>", f"</Series>{publisher}".encode()),
                )
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            session.add(
                SystemConfig(
                    key=ALIAS_KEY, value=json.dumps({"EP": "Example Press"}), value_type="str"
                )
            )
            parent = Publisher(name=library)
            session.add(parent)
            await session.flush()
            (await session.get(Series, sid)).publisher_id = parent.id
            (await session.get(Series, sid)).title = title
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            baseline = plan.series.model_copy(
                update={
                    "values": plan.series.values.model_copy(
                        update={"publisher": library, "title": title}
                    ),
                    "origins": (
                        *plan.series.origins,
                        FieldOrigin(
                            field="publisher",
                            domain=field_domain(plan.series.entity_kind, "publisher"),
                            user_override=variant == "locked",
                            observed_at=datetime.now(UTC),
                        ),
                    ),
                }
            )
            await save_metadata_baselines(session, [MetadataBaselineWrite(sid, baseline)])
        before = path.read_bytes()
        async with sec_db() as session:
            editor = await inspect_issue_sync(session, iid)
            assert ("series.publisher" in {c.key for c in editor.preview.conflicts}) != expected
        report = await refresh(sid)
        if not expected:
            assert report["counts"] == {"attention": 1}
            assert path.read_bytes() == before
            async with sec_db() as session:
                assert (await session.scalar(select(UtilityJob))).state == "COMPLETED"
            return
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as archive:
            assert fromstring(archive.read("ComicInfo.xml")).findtext("Publisher") == library
            assert fromstring(archive.read("MetronInfo.xml")).findtext("Publisher/Name") == library
            assert archive.read("page.jpg") == b"page bytes"
        assert (await refresh(sid))["counts"] == {"current": 1}


async def seed_provider_dates(factory, sid, iid, *, evidence=True):
    from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
    from pullbox.models.publisher import Publisher
    from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, field_domain
    from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
    from pullbox.services.metadata_series_refresh_state import read_series_refresh_state

    async with factory.begin() as session:
        session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
        publisher = Publisher(name="DC Comics")
        session.add(publisher)
        await session.flush()
        (await session.get(Series, sid)).publisher_id = publisher.id
        issue = await session.get(Issue, iid)
        issue.release_date = date(2026, 3, 1)
        issue.store_date = date(2026, 1, 7)
        await session.flush()
        if not evidence:
            return
        state = await read_series_refresh_state(session, sid)
        writes = []
        for kind, item, fields in (
            (MetadataEntityKind.SERIES, state.series, ["publisher"]),
            (MetadataEntityKind.ISSUE, state.issues[0], ["cover_date", "store_date"]),
        ):
            snapshot = MetadataSnapshot(
                entity_kind=kind,
                identities=item.identities,
                values=item.values,
                origins=tuple(
                    FieldOrigin(
                        field=field,
                        domain=field_domain(kind, field),
                        source=MetadataSource.METRON_API,
                        observed_at=datetime.now(UTC),
                    )
                    for field in fields
                ),
            )
            writes.append(MetadataBaselineWrite(item.local_id, snapshot))
        await save_metadata_baselines(session, writes)


@pytest.mark.parametrize(
    "day,publisher,evidence,expected",
    [
        ("<Day>7</Day>", "DC", True, set()),
        ("", "DC", True, {"issue.cover_date"}),
        ("<Day>8</Day>", "DC", True, {"issue.cover_date"}),
        ("<Day>7</Day><Volume>1989</Volume>", "DC", True, {"issue.cover_date", "series.publisher"}),
        ("<Day>7</Day>", "DC Black Label", True, {"series.publisher"}),
        ("<Day>7</Day>", "DC", False, {"issue.cover_date", "series.publisher"}),
    ],
)
async def test_verified_store_date_and_publisher_alias(
    sec_db, tmp_path, refresh, day, publisher, evidence, expected
):
    xml = (
        "<ComicInfo><Series>Example</Series><Number>50-X</Number>"
        f"<Year>2026</Year><Month>1</Month>{day}<Publisher>{publisher}</Publisher></ComicInfo>"
    )
    async with prepared(sec_db, tmp_path, comicinfo=xml) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        await seed_provider_dates(sec_db, sid, iid, evidence=evidence)
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert {c.key for c in opened.preview.conflicts} == expected
            if not expected:
                assert opened.preview.ready
                assert not next(
                    f for f in opened.preview.editor_fields if f.key == "issue.cover_date"
                ).differs
        report = await refresh(sid)
        if expected:
            assert report["counts"] == {"attention": 1}
            assert path.read_bytes() == before
            return
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert [ci.findtext(k) for k in ("Year", "Month", "Day")] == ["2026", "3", "1"]
            assert mi.findtext("CoverDate") == "2026-03-01"
            assert mi.findtext("StoreDate") == "2026-01-07"
            assert ci.findtext("Publisher") == mi.findtext("Publisher/Name") == "DC Comics"
            assert archive.read("page.jpg") == b"page bytes"
        async with sec_db() as session:
            saved = (await inspect_issue_sync(session, iid)).target.binding.metadata
            assert not saved.issues[0].overrides and not saved.series.overrides
            assert saved.issues[0].values.cover_date == date(2026, 3, 1)
            assert saved.issues[0].values.store_date == date(2026, 1, 7)
            for item, fields in (
                (saved.issues[0], {"cover_date", "store_date"}),
                (saved.series, {"publisher"}),
            ):
                assert {
                    o.field for o in item.baseline.origins if o.source == "metron_api"
                } >= fields
        assert (await refresh(sid))["counts"] == {"current": 1}


@pytest.mark.parametrize("case", ["protected", "changed", "paired", "explicit_choice"])
async def test_store_date_correction_requires_unchanged_provider_evidence(sec_db, tmp_path, case):
    from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
    from pullbox.services.issue_file_metadata import prepare_file_metadata
    from pullbox.services.issue_library_editor import library_read, save_issue_library

    xml = (
        "<ComicInfo><Series>Example</Series><Number>50-X</Number>"
        "<Year>2026</Year><Month>1</Month><Day>7</Day></ComicInfo>"
    )
    async with prepared(sec_db, tmp_path, comicinfo=xml) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        await seed_provider_dates(sec_db, sid, iid)
        async with sec_db.begin() as session:
            if case == "protected":
                revision = library_read(await issue_editor_state(session, iid)).revision
                await save_issue_library(
                    session,
                    iid,
                    IssueMetadataEditorReview.model_validate(
                        {
                            "library_revision": revision,
                            "edits": {
                                "store_date": {
                                    "source": "custom",
                                    "value": "2026-01-07",
                                    "protect": True,
                                }
                            },
                        }
                    ),
                )
            elif case == "changed":
                (await session.get(Issue, iid)).release_date = date(2026, 3, 2)
            elif case == "paired":
                path.write_bytes(staged.path.read_bytes())
                file = await session.get(LibraryFile, plan.target.binding.library_file_id)
                file.file_size = path.stat().st_size
                file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            else:
                reviewed = await prepare_file_metadata(
                    session, iid, choices={"issue.cover_date": "ComicInfo.xml"}
                )
                assert reviewed.issue.values.cover_date == date(2026, 1, 7)
                assert not reviewed.comicinfo_corrections
                return
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert any(c.key == "issue.cover_date" for c in opened.preview.conflicts)
            assert not opened.comicinfo_corrections


@pytest.mark.parametrize("title", [" Part 1", " Part 2", "Dudleytown "])
async def test_issue_title_padding_does_not_block_sync_or_change_library(
    sec_db, tmp_path, refresh, title
):
    xml = f"<ComicInfo><Number>50-X</Number><Title>{title.strip()}</Title></ComicInfo>"
    async with prepared(sec_db, tmp_path, comicinfo=xml) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            (await session.get(Issue, iid)).title = title
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert not opened.preview.conflicts
            field = next(f for f in opened.preview.editor_fields if f.key == "issue.title")
            assert not field.differs
            assert opened.preview.ready
        report = await refresh(sid)
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as archive:
            assert fromstring(archive.read("ComicInfo.xml")).findtext("Title") == title.strip()
            assert (
                fromstring(archive.read("MetronInfo.xml")).findtext("Stories/Story")
                == title.strip()
            )
            assert archive.read("page.jpg") == b"page bytes"
        async with sec_db() as session:
            assert (await session.get(Issue, iid)).title == title
            assert not (await inspect_issue_sync(session, iid)).preview.conflicts
        done = path.read_bytes(), path.stat().st_mtime_ns
        assert (await refresh(sid))["counts"] == {"current": 1}
        assert (path.read_bytes(), path.stat().st_mtime_ns) == done


@pytest.mark.parametrize("title", [" Part  1 ", " part 1 ", " Part 1! ", " Part 2 "])
async def test_issue_title_substantive_differences_still_need_review(
    sec_db, tmp_path, refresh, title
):
    xml = "<ComicInfo><Number>50-X</Number><Title>Part 1</Title></ComicInfo>"
    async with prepared(sec_db, tmp_path, comicinfo=xml) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            (await session.get(Issue, iid)).title = title
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert [c.key for c in opened.preview.conflicts] == ["issue.title"]
            assert next(f for f in opened.preview.editor_fields if f.key == "issue.title").differs
        assert (await refresh(sid))["counts"] == {"attention": 1}
        assert path.read_bytes() == before


async def install_comicinfo_rating(factory, path, plan, label):
    with ZipFile(path, "w") as archive:
        archive.writestr("page.jpg", b"page bytes")
        archive.writestr(
            "ComicInfo.xml",
            f"<ComicInfo><Number>50-X</Number><AgeRating>{label}</AgeRating></ComicInfo>",
        )
    async with factory.begin() as session:
        file = await session.get(LibraryFile, plan.target.binding.library_file_id)
        file.file_size = path.stat().st_size
        file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))


@pytest.mark.parametrize("label", ["PARENTAL ADVISORY", "Parental Advisory", "MA15+"])
async def test_comicinfo_only_rating_retains_label_without_assigning_a_classification(
    sec_db, tmp_path, refresh, label
):
    from pullbox.services.issue_file_metadata import prepare_file_metadata
    from pullbox.services.issue_library_editor import library_read

    async with prepared(sec_db, tmp_path) as (path, _, plan):
        await install_comicinfo_rating(sec_db, path, plan, label)
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        async with sec_db() as session:
            # A plain review (including download recovery) is not a sync request.
            plain = await prepare_file_metadata(session, iid)
            assert [c.key for c in plain.preview.conflicts] == ["xml.AgeRating"]
            assert plain.issue.values.content_rating is None
            opened = await inspect_issue_sync(session, iid)
            assert not [c.key for c in opened.preview.conflicts if not c.fill_source]
            suggestion = next(
                c for c in opened.preview.conflicts if c.key == "issue.content_rating"
            )
            assert suggestion.fill_source == "ComicInfo.xml"
            assert suggestion.options[0].value == label
            assert (await session.get(Issue, iid)).content_rating is None
        report = await refresh(sid)
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as archive:
            assert fromstring(archive.read("ComicInfo.xml")).findtext("AgeRating") == label
            assert fromstring(archive.read("MetronInfo.xml")).find("AgeRating") is None
            assert archive.read("page.jpg") == b"page bytes"
        async with sec_db() as session:
            issue = await session.get(Issue, iid)
            assert (issue.content_rating, issue.age_classification) == (label, None)
            saved = library_read(await issue_editor_state(session, iid))
            assert saved.source_labels["content_rating"] == "ComicInfo.xml"
            assert saved.xml_rating_choice is None
            assert not (await inspect_issue_sync(session, iid)).preview.conflicts
        before = path.read_bytes(), path.stat().st_mtime_ns
        assert (await refresh(sid))["counts"] == {"current": 1}
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before


@pytest.mark.parametrize("saved", ["Teen", None])
async def test_comicinfo_label_does_not_replace_saved_rating_or_protected_blank(
    sec_db, tmp_path, refresh, saved
):
    from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
    from pullbox.services.issue_library_editor import library_read, save_issue_library

    async with prepared(sec_db, tmp_path) as (path, _, plan):
        await install_comicinfo_rating(sec_db, path, plan, "PARENTAL ADVISORY")
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        async with sec_db.begin() as session:
            rev = library_read(await issue_editor_state(session, iid)).revision
            edit = (
                {"source": "custom", "value": saved, "protect": False}
                if saved
                else {"source": "clear", "protect": True}
            )
            await save_issue_library(
                session,
                iid,
                IssueMetadataEditorReview.model_validate(
                    {"library_revision": rev, "edits": {"content_rating": edit}}
                ),
            )
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert any(
                c.key == "xml.AgeRating" and not c.fill_source for c in opened.preview.conflicts
            )
        assert (await refresh(sid))["counts"] == {"attention": 1}
        async with sec_db() as session:
            assert (await session.get(Issue, iid)).content_rating == saved
        assert path.read_bytes() == before


@pytest.mark.parametrize("embedded,catalog", [(1, 36), (1, None), (3, 36), (3, None), (36, 36)])
async def test_file_page_count_sync_repairs_xml_without_changing_catalog(
    sec_db, tmp_path, refresh, embedded, catalog
):
    xml = f"<ComicInfo><Number>50-X</Number><PageCount>{embedded}</PageCount></ComicInfo>"
    async with prepared(sec_db, tmp_path, comicinfo=xml) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            (await session.get(Issue, iid)).page_count = catalog
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert not opened.preview.conflicts
            assert opened.preview.file_page_count == 1
        report = await refresh(sid)
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as archive:
            for name in ("ComicInfo.xml", "MetronInfo.xml"):
                assert fromstring(archive.read(name)).findtext("PageCount") == "1"
            assert archive.read("page.jpg") == b"page bytes"
        async with sec_db() as session:
            assert (await session.get(Issue, iid)).page_count == catalog
            assert (
                await session.get(LibraryFile, plan.target.binding.library_file_id)
            ).page_count == 1
        assert (await refresh(sid))["counts"] == {"current": 1}


async def test_file_page_count_sync_is_independent_of_catalog_lock(sec_db, tmp_path, refresh):
    from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
    from pullbox.services.issue_library_editor import library_read, save_issue_library

    xml = "<ComicInfo><Number>50-X</Number><PageCount>36</PageCount></ComicInfo>"
    async with prepared(sec_db, tmp_path, comicinfo=xml) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            await session.flush()
            rev = library_read(await issue_editor_state(session, iid)).revision
            await save_issue_library(
                session,
                iid,
                IssueMetadataEditorReview.model_validate(
                    {
                        "library_revision": rev,
                        "edits": {
                            "page_count": {"source": "custom", "value": "36", "protect": True}
                        },
                    }
                ),
            )
        assert (await refresh(sid))["counts"] == {"written": 1}
        with ZipFile(path) as archive:
            for name in ("ComicInfo.xml", "MetronInfo.xml"):
                assert fromstring(archive.read(name)).findtext("PageCount") == "1"
        async with sec_db() as session:
            assert (await session.get(Issue, iid)).page_count == 36
        assert (await refresh(sid))["counts"] == {"current": 1}


@pytest.mark.parametrize("language", ["en", "EN", "Fr"])
async def test_language_follows_the_comic_not_the_whole_series(sec_db, tmp_path, refresh, language):
    comicinfo = f"<ComicInfo><Number>50-X</Number><LanguageISO>{language}</LanguageISO></ComicInfo>"
    async with prepared(sec_db, tmp_path, comicinfo=comicinfo) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert not opened.preview.conflicts
            assert opened.series.values.language == language.lower()
        report = await refresh(sid)
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            assert (
                fromstring(archive.read("ComicInfo.xml")).findtext("LanguageISO")
                == language.lower()
            )
            series = fromstring(archive.read("MetronInfo.xml")).find("Series")
            assert series.get("lang") == language.lower()
        async with sec_db() as session:
            assert (await issue_editor_state(session, iid)).series.values.language is None
            opened = await inspect_issue_sync(session, iid)
            assert opened.preview.unchanged and not opened.preview.conflicts
        done = path.read_bytes(), path.stat().st_mtime_ns
        again = await refresh(sid)
        assert again["counts"] == {"current": 1}, again["targets"]
        assert done == (path.read_bytes(), path.stat().st_mtime_ns)


@pytest.mark.parametrize(
    ("ci_code", "mi_code", "library_code"),
    [
        ("EN", "en", None),
        ("EN", None, None),
        (None, "en", None),
        ("en", "en", "EN"),
        ("English", "en-US", None),
        ("eng", "English", None),
        ("en", "en", "en_US"),
    ],
)
async def test_refresh_normalizes_only_agreed_language_in_existing_pair(
    sec_db, tmp_path, refresh, ci_code, mi_code, library_code
):
    from pullbox.services.issue_file_metadata import prepare_file_metadata
    from pullbox.services.metadata_sync import pair_review_reason

    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        await seed_languages(sec_db, path, staged, plan, ci_code, mi_code)
        if library_code:
            await save_language(sec_db, sid, library_code)
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert opened.preview.ready and not opened.preview.conflicts
            if not library_code:
                assert not pair_review_reason(await prepare_file_metadata(session, iid))
        report = await refresh(sid)
        assert report["counts"] == {"current" if library_code else "written": 1}, report["targets"]
        with ZipFile(path) as archive:
            assert fromstring(archive.read("ComicInfo.xml")).findtext("LanguageISO") == "en"
            assert fromstring(archive.read("MetronInfo.xml")).find("Series").get("lang") == "en"
        async with sec_db() as session:
            assert (await issue_editor_state(session, iid)).series.values.language == (
                "en" if library_code else None
            )
        assert (await refresh(sid))["counts"] == {"current": 1}


async def save_language(factory, sid, value):
    from pullbox.schemas.series_metadata_editor import SeriesMetadataEditorReview
    from pullbox.services.series_metadata_editor import prepare_series_editor, save_series_editor

    choice = (
        {"action": "clear", "protect_from_refresh": True}
        if value is None
        else {"action": "set", "value": value, "protect_from_refresh": False}
    )
    edit = SeriesMetadataEditorReview.model_validate(
        {"mode": "library_only", "edits": {"language": choice}}
    )
    async with factory() as session:
        key = (await prepare_series_editor(session, sid, edit)).preview.review_key
        await save_series_editor(session, sid, edit, key)
        await session.commit()


async def seed_languages(factory, path, staged, plan, ci_code, mi_code, *, single=False):
    with ZipFile(staged.path) as source, ZipFile(path, "w") as archive:
        for entry in source.namelist():
            data = source.read(entry)
            if entry == "ComicInfo.xml" and ci_code:
                data = data.replace(
                    b"</ComicInfo>", f"<LanguageISO>{ci_code}</LanguageISO></ComicInfo>".encode()
                )
            if entry == "MetronInfo.xml":
                if single:
                    continue
                if mi_code:
                    data = data.replace(b"<Series ", f'<Series lang="{mi_code}" '.encode(), 1)
                    assert b'lang="' in data
            archive.writestr(entry, data)
    async with factory.begin() as session:
        file = await session.get(LibraryFile, plan.target.binding.library_file_id)
        file.file_size = path.stat().st_size
        file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))


@pytest.mark.parametrize("scenario", ["locked_blank", "other_library", "different_xml", "invalid"])
async def test_language_never_overwrites_disagreements(sec_db, tmp_path, refresh, scenario):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        code = "en-invalid" if scenario == "invalid" else "en"
        await seed_languages(
            sec_db, path, staged, plan, code, "fr", single=scenario != "different_xml"
        )
        if scenario in {"locked_blank", "other_library"}:
            await save_language(sec_db, sid, None if scenario == "locked_blank" else "de")
        before = path.read_bytes(), path.stat().st_mtime_ns
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            conflict = next(c for c in opened.preview.conflicts if c.key == "series.language")
            if scenario == "different_xml":
                labels = {item.value for item in conflict.options}
                assert {"en - English", "fr - French"} <= labels
        report = await refresh(sid)
        assert report["counts"] == {"attention": 1}, report["targets"]
        assert before == (path.read_bytes(), path.stat().st_mtime_ns)


@pytest.mark.parametrize("scenario", ["empty", "conflict", "protected", "wrong_issue"])
async def test_refresh_repairs_one_document_only_when_safe(sec_db, tmp_path, refresh, scenario):
    number = "51" if scenario == "wrong_issue" else "50-X"
    comicinfo = (
        f"<ComicInfo><Number>{number}</Number><Series>Example</Series>"
        "<Summary>Existing story</Summary><PageCount>32</PageCount>"
        "<Writer>A. Creator</Writer></ComicInfo>"
    )
    async with prepared(
        sec_db, tmp_path, comicinfo=comicinfo.replace("51</Number>", "50-X</Number>")
    ) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            if scenario == "conflict":
                (await session.get(Issue, iid)).description = "Independent edit"
            if scenario == "protected":
                from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
                from pullbox.services.issue_library_editor import library_read, save_issue_library

                await session.flush()
                rev = library_read(await issue_editor_state(session, iid)).revision
                await save_issue_library(
                    session,
                    iid,
                    IssueMetadataEditorReview.model_validate(
                        {
                            "library_revision": rev,
                            "edits": {"description": {"source": "clear", "protect": True}},
                        }
                    ),
                )
            if scenario == "wrong_issue":
                with ZipFile(path, "w") as z:
                    z.writestr("page.jpg", b"page bytes")
                    z.writestr("ComicInfo.xml", comicinfo)
                file = await session.get(LibraryFile, plan.target.binding.library_file_id)
                file.file_size = path.stat().st_size
                file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        original = path.read_bytes(), path.stat().st_mtime_ns
        report = await refresh(sid)
        if scenario != "empty":
            assert report["counts"] == {"attention": 1}, report
            assert original == (path.read_bytes(), path.stat().st_mtime_ns)
            if scenario == "conflict":
                assert "summary" in report["targets"][0]["reason"].lower()
            return
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as z:
            assert z.read("page.jpg") == b"page bytes"
            for name in ("ComicInfo.xml", "MetronInfo.xml"):
                assert fromstring(z.read(name)).findtext("Summary") == "Existing story"
                assert b"A. Creator" in z.read(name)
        async with sec_db() as session:
            issue = await session.get(Issue, iid)
            assert issue.description == "Existing story" and issue.page_count is None
            assert "description" not in (await issue_editor_state(session, iid)).issues[0].overrides
        done = path.read_bytes(), path.stat().st_mtime_ns
        again = await refresh(sid)
        assert again["counts"] == {"current": 1}, again["targets"]
        assert done == (path.read_bytes(), path.stat().st_mtime_ns)


@pytest.mark.parametrize(
    "scenario", ["exact", "wrong_parent", "wrong_number", "ambiguous", "incomplete", "unavailable"]
)
async def test_embedded_id_needs_exact_linked_catalog_evidence(
    authenticated_client, sec_db, tmp_path, refresh, monkeypatch, scenario
):
    client = authenticated_client
    configured = await client.put(
        "/api/v1/metadata/sources/metron_api",
        json=policy(credential="synthetic-token"),
        headers=csrf(client),
    )
    assert configured.status_code == 200
    calls = []

    async def catalog(self, source, external_id, *, page=1):
        calls.append((external_id, page))
        if scenario == "unavailable":
            return MetadataFetch(status=SourceStatus.TIMEOUT)
        row = issue_row(
            external_id="42",
            series_external_id="13" if scenario == "wrong_parent" else "12",
            issue_number_text="51" if scenario == "wrong_number" else "50-X",
        )
        rows = [row]
        if scenario == "ambiguous":
            rows.append(row.model_copy(update={"external_id": "321"}))
        return MetadataFetch(
            status=SourceStatus.OK,
            data=MetadataPage(results=rows, total=len(rows) + int(scenario == "incomplete")),
        )

    monkeypatch.setattr(MetadataSourceRegistry, "issues", catalog)
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        with ZipFile(staged.path) as source, ZipFile(path, "w") as z:
            for entry in source.namelist():
                content = source.read(entry)
                if entry == "MetronInfo.xml":
                    content = content.replace(
                        b"</IDS>", b'<ID source="Comic Vine">12345</ID></IDS>'
                    )
                    assert b"12345" in content
                z.writestr(entry, content)
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            series = await session.get(Series, sid)
            series.comicvine_id = 1234
            session.add(
                SeriesExternalIdentity(
                    series_id=sid,
                    identity_namespace="comicvine",
                    external_id="1234",
                    verification_state="verified",
                    evidence_kind="legacy_backfill",
                )
            )
            issue = await session.get(Issue, iid)
            issue.comicvine_id = 12345
            claim = await session.scalar(
                select(IssueExternalIdentity).where(IssueExternalIdentity.issue_id == iid)
            )
            claim.identity_namespace = "comicvine"
            claim.external_id = "12345"
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        original = path.read_bytes(), path.stat().st_mtime_ns
        report = await refresh(sid)
        assert calls == [("12", 1)], report["targets"]
        async with sec_db() as session:
            linked = await session.scalar(
                select(IssueExternalIdentity).where(
                    IssueExternalIdentity.issue_id == iid,
                    IssueExternalIdentity.identity_namespace == "metron",
                )
            )
            if scenario == "exact":
                assert (
                    linked
                    and linked.external_id == "42"
                    and linked.verification_state == "verified"
                ), report["targets"]
                assert report["counts"] == {"written": 1}, report["targets"]
                with ZipFile(path) as archive:
                    url = "https://comicvine.gamespot.com/issue/4000-12345/"
                    assert fromstring(archive.read("ComicInfo.xml")).findtext("Web") == url
                    assert fromstring(archive.read("MetronInfo.xml")).findtext("URLs/URL") == url
                    assert archive.read("page.jpg") == b"page bytes"
                original = path.read_bytes(), path.stat().st_mtime_ns
                assert (await refresh(sid))["counts"] == {"current": 1}
            else:
                assert not linked
                assert report["counts"] == {"attention": 1}
        assert original == (path.read_bytes(), path.stat().st_mtime_ns)


@pytest.fixture
def refresh_issue(authenticated_client, queue, monkeypatch):
    import pullbox.api.v1.issue_metadata_links as api
    from pullbox.schemas.issue_metadata_links import IssueRefreshRead

    async def unchanged(session, ident, **kwargs):
        return IssueRefreshRead(issue_id=ident, outcomes=[])

    monkeypatch.setattr(api, "refresh_issue_from_sources", unchanged)
    monkeypatch.setattr(api, "_get_manager", lambda: queue)
    monkeypatch.setattr(api, "_schedule_dispatch", lambda manager: None)

    async def run(iid):
        result = await authenticated_client.post(
            f"/api/v1/issues/{iid}/refresh-metadata", headers=csrf(authenticated_client)
        )
        assert result.status_code == 200, result.text
        return result.json()["file_sync"]

    return run


@pytest.mark.parametrize(
    "case",
    [
        "comicvine",
        "metron",
        "priority_mismatch",
        "backfilled",
        "altered_import",
        "no_crosswalk",
        "catalog_missing",
        "catalog_unavailable",
        "catalog_lost_after_preview",
        "local_pair",
        "local_pair_store_origin",
        "local_pair_distinct",
        "local_pair_month_only",
        "local_pair_stale",
        "local_pair_wrong_store",
        "local_pair_wrong_day",
        "local_pair_wrong_parent",
        "local_pair_no_marker",
        "local_pair_shared",
        "local_pair_shared_missing_hash",
        "local_pair_shared_changed",
        "local_pair_shared_wrong_month",
        "local_pair_shared_wrong_day",
        "local_pair_shared_wrong_title",
        "local_pair_shared_no_gcd",
        "local_pair_locked",
        "local_pair_priority",
        "local_pair_api_first",
        "wrong_parent",
        "wrong_number",
        "no_evidence",
        "different_day",
        "different_store",
        "protected",
        "changed_after_preview",
    ],
)
async def test_cover_date_requires_verified_priority_and_same_store_date(
    authenticated_client, sec_db, tmp_path, monkeypatch, queue, refresh_issue, case
):
    from pullbox.core.metadata_identity import (
        ExternalIdentityRef,
        IdentityNamespace,
        MetadataEntityKind,
    )
    from pullbox.core.metadata_identity import MetadataSource as Source
    from pullbox.providers.metadata.sources import ComicVineLocalSource
    from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, field_domain
    from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
    from pullbox.services.metadata_read_cache import MetadataReadCache

    client = authenticated_client
    local_pair = case.startswith("local_pair")
    shared = case.startswith("local_pair_shared")
    if local_pair:
        import sqlite3
        from contextlib import closing

        from tests.api.test_gcd_local import activate, gcd_dump

        catalog = gcd_dump(tmp_path / "local.db")
        with closing(sqlite3.connect(catalog)) as db, db:
            if shared or case == "local_pair_month_only":
                db.execute("ALTER TABLE gcd_issue ADD COLUMN publication_date TEXT")
                label = {
                    "local_pair_shared_wrong_month": "May 2026",
                    "local_pair_shared_wrong_day": "April 23, 2026",
                }.get(case, "April 2026")
                db.execute("UPDATE gcd_issue SET publication_date=? WHERE id=12", (label,))
            db.execute(
                "UPDATE gcd_issue SET key_date=?, on_sale_date=? WHERE id=12",
                (
                    "2026-04-23"
                    if case in {"local_pair_wrong_day", "local_pair_distinct"}
                    else "2026-04-22",
                    "2026-04-21" if case == "local_pair_wrong_store" else "2026-04-22",
                ),
            )
        assert (await activate(client, catalog)).status_code == 200
    cv_rank = 50 if case in {"metron", "priority_mismatch"} else 20
    if local_pair and case != "local_pair_api_first":
        cv_rank = 10
    for source, settings in (
        (
            "metron_api",
            policy(
                credential="test-only-token", priority=1 if case == "local_pair_priority" else 30
            ),
        ),
        (
            "comicvine_local",
            policy(
                priority=40,
                domain_priorities={"core": cv_rank},
            ),
        ),
    ):
        response = await client.put(
            f"/api/v1/metadata/sources/{source}", json=settings, headers=csrf(client)
        )
        assert response.status_code == 200, response.text
    first = date(2026, 4, 1)
    store = date(2026, 4, 22)
    cv_date = (
        date(2026, 4, 23)
        if case in {"different_day", "local_pair_distinct", "local_pair_month_only"}
        else store
    )
    current = first if case == "metron" else cv_date
    cv = issue_row(
        source=Source.COMICVINE_LOCAL,
        identity_namespace=IdentityNamespace.COMICVINE,
        external_id="12345",
        series_external_id="1234",
        cover_date=cv_date,
        store_date=store,
    )
    metron = issue_row(
        external_id="42",
        series_external_id="13" if case == "wrong_parent" else "12",
        issue_number_text="51" if case == "wrong_number" else "50-X",
        cover_date=first,
        store_date=first if case == "different_store" else store,
        cross_identities=(
            ExternalIdentityRef(IdentityNamespace.COMICVINE, MetadataEntityKind.ISSUE, "12345"),
        ),
    )
    if case == "no_crosswalk":
        metron = metron.model_copy(update={"cross_identities": ()})
    available = case != "no_evidence"
    backfilled = case in {"backfilled", "altered_import", "no_crosswalk"}

    async def local(self, external_id):
        assert external_id == "12345"
        if case in {"catalog_missing", "catalog_unavailable"} or (
            case == "catalog_lost_after_preview" and not available
        ):
            from pullbox.services.metadata_discovery import MetadataSourceError

            raise MetadataSourceError(
                SourceStatus.UNAVAILABLE
                if case == "catalog_unavailable"
                else SourceStatus.UNCONFIGURED
            )
        if local_pair and not available:
            return MetadataFetch(status=SourceStatus.UNAVAILABLE)
        return MetadataFetch(status=SourceStatus.OK, data=cv)

    async def cached(self, source, revision, identifier):
        if source == Source.METRON_API and available and not local_pair:
            assert identifier == "42"
            return datetime.now(UTC), metron
        return None

    monkeypatch.setattr(ComicVineLocalSource, "issue", local)
    monkeypatch.setattr(MetadataReadCache, "peek_issue", cached)
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        marker = (
            "" if shared or backfilled or case == "local_pair_no_marker" else " [cv_issue_id:12345]"
        )
        extra = b'<ID source="Grand Comics Database">12</ID>' if local_pair else b""
        with ZipFile(staged.path) as source, ZipFile(path, "w") as output:
            output.writestr("page.jpg", source.read("page.jpg"))
            output.writestr(
                "ComicInfo.xml",
                source.read("ComicInfo.xml").replace(
                    b"</ComicInfo>",
                    f"<Year>2026</Year><Month>4</Month><Day>{cv_date.day}</Day>"
                    f"<Notes>[cv_vol_id:1234]{marker}</Notes></ComicInfo>".encode(),
                ),
            )
            mi = source.read("MetronInfo.xml").replace(
                b"</IDS>", b'<ID source="Comic Vine">12345</ID>' + extra + b"</IDS>"
            )
            if shared:
                title = "Other" if case == "local_pair_shared_wrong_title" else "Example"
                gcd_id = "" if case == "local_pair_shared_no_gcd" else extra.decode()
                mi = (
                    '<MetronInfo><IDS><ID source="Comic Vine" primary="true">12345</ID>'
                    f'{gcd_id}</IDS><Series id="1234"><Name>{title}</Name>'
                    "<StartYear>1992</StartYear></Series><Number>50-X</Number></MetronInfo>"
                ).encode()
            output.writestr(
                "MetronInfo.xml",
                mi.replace(
                    b"</MetronInfo>",
                    b"<CoverDate>2026-04-01</CoverDate><StoreDate>2026-04-22</StoreDate></MetronInfo>",
                ),
            )
        async with sec_db.begin() as s:
            s.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            (await s.get(Series, sid)).comicvine_id = 1234
            issue = await s.get(Issue, iid)
            issue.comicvine_id = 12345
            issue.release_date = current
            issue.store_date = store
            if local_pair:
                gcd = dict(
                    identity_namespace="gcd",
                    verification_state="verified",
                    evidence_kind="provider_result",
                )
                s.add(
                    SeriesExternalIdentity(
                        series_id=sid,
                        external_id="3001" if case == "local_pair_wrong_parent" else "2999",
                        **gcd,
                    )
                )
                s.add(IssueExternalIdentity(issue_id=iid, external_id="12", **gcd))
            for model, owner, external in (
                (SeriesExternalIdentity, {"series_id": sid}, "1234"),
                (IssueExternalIdentity, {"issue_id": iid}, "12345"),
            ):
                s.add(
                    model(
                        **owner,
                        identity_namespace="comicvine",
                        external_id=external,
                        verification_state="verified",
                        evidence_kind="legacy_backfill",
                    )
                )
            f = await s.get(LibraryFile, plan.target.binding.library_file_id)
            if shared or case == "catalog_missing":
                import hashlib

                f.file_hash = (
                    None
                    if case == "local_pair_shared_missing_hash"
                    else hashlib.sha256(
                        b"old" if case == "local_pair_shared_changed" else path.read_bytes()
                    ).hexdigest()
                )
            f.file_size = path.stat().st_size
            f.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            await s.flush()
            member = (await issue_editor_state(s, iid)).issues[0]
            kind = MetadataEntityKind.ISSUE
            baseline = MetadataSnapshot(
                entity_kind=kind,
                identities=member.identities,
                values=member.values,
                origins=tuple(
                    FieldOrigin(
                        field=k,
                        domain=field_domain(kind, k),
                        observed_at=datetime.now(UTC),
                        user_override=case in {"protected", "local_pair_locked"}
                        and k == "cover_date",
                        source=Source.COMICVINE_LOCAL
                        if case == "local_pair_store_origin" and k == "store_date"
                        else None,
                    )
                    for k in ("cover_date", "store_date")
                ),
            )
            await save_metadata_baselines(s, [MetadataBaselineWrite(iid, baseline)])
        before = path.read_bytes()
        if backfilled:
            import hashlib

            from pullbox.services import legacy_import_count

            async def original_digest(session, target):
                assert target.path == path
                return hashlib.sha256(before if case != "altered_import" else b"old").hexdigest()

            monkeypatch.setattr(legacy_import_count, "legacy_import_digest", original_digest)
        safe = case in {
            "comicvine",
            "metron",
            "changed_after_preview",
            "catalog_lost_after_preview",
            "backfilled",
            "local_pair",
            "local_pair_store_origin",
            "local_pair_stale",
            "local_pair_distinct",
        }
        async with sec_db() as s:
            opened = await inspect_issue_sync(s, iid)
            if case in {"catalog_missing", "catalog_unavailable"}:
                conflict = next(c for c in opened.preview.conflicts if c.key == "issue.cover_date")
                assert "Comic Vine Local" in conflict.note
                assert not conflict.selected and not conflict.recommended_source
            if case == "local_pair_month_only":
                row = next(c for c in opened.preview.conflicts if c.key == "issue.cover_date")
                assert not row.selected and not row.fill_source
                assert row.recommended_source == "library"
                assert "2026-04-23" in row.note and "month only" in row.note
            if case in {
                "local_pair_locked",
                "local_pair_wrong_day",
                "local_pair_wrong_store",
                "local_pair_wrong_parent",
                "local_pair_priority",
            }:
                assert not any(c.recommended_source for c in opened.preview.conflicts)
            if shared:
                from pullbox.services.issue_file_metadata import prepare_file_metadata
                from pullbox.services.metadata_sync import safe_sync_correction

                automatic = await prepare_file_metadata(s, iid, automatic_pair=True)
                for preview in (opened, automatic):
                    assert any(c.key == "issue.cover_date" for c in preview.preview.conflicts) == (
                        case != "local_pair_shared"
                    )
                    if case == "local_pair_shared":
                        dates = [
                            c
                            for c in preview.preview.changes
                            if c.field == "MetronInfo/CoverDate[1]"
                        ]
                        assert len(dates) == 1 and safe_sync_correction(preview, dates[0])
                        assert dates[0].after == current.isoformat()
                assert path.read_bytes() == before
                return
            assert {c.key for c in opened.preview.conflicts} == (
                set() if safe else {"issue.cover_date"}
            )
        assert path.read_bytes() == before
        if case == "catalog_missing":
            from tests.integration.metadata_identity.test_library_sync import preview
            from tests.integration.metadata_identity.test_metadata_conflicts import analyze

            _, _, comparison = await analyze(sec_db)
            assert comparison["review"]
            assert "issue.cover_date" in {f["key"] for f in comparison["fields"]}
            _, _, rows = await preview(sec_db)
            assert set(rows) == {-sid, iid}
            assert rows[iid]["review"] and not rows[iid]["ready"]
        if case == "backfilled":
            # Resolving a date does not authorize an additional edit to the Notes marker.
            assert opened.preview.ready
            assert {c.field for c in opened.preview.changes} == {
                "ComicInfo/Notes[1]",
                "ComicInfo/Web[1]",
                "MetronInfo/CoverDate[1]",
                "MetronInfo/URLs[1]/URL[1]",
                "MetronInfo/URLs[1]/URL[1]/@primary",
            }
            assert await refresh_issue(iid) == "review"
            assert path.read_bytes() == before
            return
        if not safe:
            assert await refresh_issue(iid) == "review"
            assert path.read_bytes() == before
            return
        assert await refresh_issue(iid) == "queued"
        if case in {"changed_after_preview", "local_pair_stale", "catalog_lost_after_preview"}:
            available = False
        await queue.dispatch_next()
        if not available:
            assert path.read_bytes() == before
            return
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("Day") == str(current.day)
            assert mi.findtext("CoverDate") == current.isoformat()
            assert mi.findtext("StoreDate") == store.isoformat()
            assert archive.read("page.jpg") == b"page bytes"
        async with sec_db() as s:
            member = (await issue_editor_state(s, iid)).issues[0]
            assert (member.values.cover_date, member.values.store_date) == (current, store)
            assert "cover_date" not in member.overrides
        assert await refresh_issue(iid) == "current"


@pytest.mark.parametrize("mi_code", ["en", "fr"])
async def test_issue_refresh_normalizes_only_matching_file_language(
    sec_db, queue, refresh_issue, tmp_path, mi_code
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        await seed_languages(sec_db, path, staged, plan, "EN", mi_code)
        before = path.read_bytes()
        if mi_code == "fr":
            assert await refresh_issue(iid) == "review"
            assert path.read_bytes() == before
            return
        assert await refresh_issue(iid) == "queued"
        await queue.dispatch_next()
        with ZipFile(path) as archive:
            assert fromstring(archive.read("ComicInfo.xml")).findtext("LanguageISO") == "en"
            assert fromstring(archive.read("MetronInfo.xml")).find("Series").get("lang") == "en"
        async with sec_db() as session:
            assert (await issue_editor_state(session, iid)).series.values.language is None
        assert await refresh_issue(iid) == "current"


@pytest.mark.parametrize("case", ["append", "changed_link", "unrelated_title"])
async def test_issue_refresh_only_appends_missing_verified_ids(
    sec_db, tmp_path, refresh_issue, queue, case
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        state = plan.target.binding.metadata
        iid = state.issues[0].local_id
        await seed_languages(sec_db, path, staged, plan, None, None)
        claim = dict(
            identity_namespace="gcd", verification_state="verified", evidence_kind="user_selection"
        )
        async with sec_db.begin() as session:
            session.add_all(
                [
                    SeriesExternalIdentity(
                        series_id=state.series.local_id, external_id="333", **claim
                    ),
                    IssueExternalIdentity(issue_id=iid, external_id="987", **claim),
                ]
            )
            if case == "unrelated_title":
                (await session.get(Issue, iid)).title = "Unsynchronized title"
        before = path.read_bytes()
        with ZipFile(path) as archive:
            original = archive.read("ComicInfo.xml")
            old = fromstring(archive.read("MetronInfo.xml"))
            primary = old.find("IDS/ID")
            assert primary.get("primary") == "true"
        if case == "unrelated_title":
            assert await refresh_issue(iid) == "review"
            assert path.read_bytes() == before
            return
        assert await refresh_issue(iid) == "queued"
        assert path.read_bytes() == before
        if case == "changed_link":
            async with sec_db.begin() as session:
                link = await session.scalar(
                    select(IssueExternalIdentity).where(
                        IssueExternalIdentity.issue_id == iid,
                        IssueExternalIdentity.identity_namespace == "gcd",
                    )
                )
                link.external_id = "988"
        await queue.dispatch_next()
        if case == "changed_link":
            assert path.read_bytes() == before
            return
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            url = "https://www.comics.org/issue/987/"
            assert archive.read("ComicInfo.xml") == original.replace(
                b"</ComicInfo>", f"<Web>{url}</Web></ComicInfo>".encode()
            )
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert [(node.text, node.attrib) for node in mi.findall("URLs/URL")] == [
                (url, {"primary": "true"})
            ]
            assert [(node.text, node.attrib) for node in mi.findall("IDS/ID")] == [
                (primary.text, primary.attrib),
                ("987", {"source": "Grand Comics Database"}),
            ]
            assert mi.find("Series").attrib == old.find("Series").attrib
        assert await refresh_issue(iid) == "current"


@pytest.mark.parametrize("changed", [False, True])
async def test_issue_refresh_rechecks_missing_document_before_write(
    sec_db, refresh_issue, queue, tmp_path, changed
):
    async with prepared(
        sec_db,
        tmp_path,
        comicinfo="<ComicInfo><Number>50-X</Number><Summary>Original</Summary></ComicInfo>",
    ) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
        assert await refresh_issue(iid) == "queued"
        if changed:
            with ZipFile(path, "a") as archive:
                archive.writestr("external.txt", b"changed")
        before = path.read_bytes()
        await queue.dispatch_next()
        if changed:
            assert path.read_bytes() == before
        else:
            with ZipFile(path) as archive:
                assert fromstring(archive.read("MetronInfo.xml")).findtext("Summary") == "Original"


async def test_resolved_genre_is_no_longer_a_series_exception(
    sec_db, authenticated_client, queue, refresh, monkeypatch, tmp_path
):
    import pullbox.api.v1.issue_metadata_links as api

    monkeypatch.setattr(api, "_get_manager", lambda: queue)
    monkeypatch.setattr(api, "_schedule_dispatch", lambda manager: None)
    client = authenticated_client
    async with prepared(
        sec_db,
        tmp_path,
        comicinfo="<ComicInfo><Number>50-X</Number><Genre>Thriller</Genre></ComicInfo>",
    ) as (path, staged, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        sid = plan.target.binding.metadata.series.local_id
        with ZipFile(staged.path) as source, ZipFile(path, "w") as z:
            for entry in source.namelist():
                content = source.read(entry)
                if entry == "MetronInfo.xml":
                    assert b"Thriller" in content
                    content = content.replace(b"Thriller", b"Historical")
                z.writestr(entry, content)
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        before = path.read_bytes()
        report = await refresh(sid)
        assert report["counts"] == {"attention": 1}
        assert path.read_bytes() == before
        assert "genre" in report["targets"][0]["reason"].lower(), report["targets"]
        url = f"/api/v1/issues/{iid}/file-metadata"
        choices = {"xml.Genre": "ComicInfo.xml"}
        preview = await client.post(
            url + "/preview", json={"choices": choices}, headers=csrf(client)
        )
        assert preview.status_code == 200, preview.text
        written = await client.post(
            url + "/write",
            json={"choices": choices, "review_key": preview.json()["review_key"]},
            headers=csrf(client),
        )
        assert written.status_code == 202, written.text
        status = f"/api/v1/series/{sid}/metadata-propagation/job"
        assert (await client.get(status)).json()["counts"] == {"attention": 1}
        await queue.dispatch_next()
        assert path.read_bytes() != before
        # SQLite CURRENT_TIMESTAMP has no fractional part. Reproduce a fast
        # resolution in the same second, regardless of how slow this test ran.
        from sqlalchemy import func, update

        from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication
        from pullbox.utilities.models import UtilityJob

        async with sec_db.begin() as session:
            previous = await session.get(UtilityJob, report["job"]["id"])
            await session.execute(
                update(ArchiveMetadataPublication)
                .where(
                    ArchiveMetadataPublication.library_file_id
                    == plan.target.binding.library_file_id
                )
                .values(
                    updated_at=func.datetime(
                        datetime.fromisoformat(previous.completed_at).replace(microsecond=0)
                    )
                )
            )
        resolved = (await client.get(status)).json()
        assert resolved["counts"] == {"current": 1}, resolved["targets"]
        assert not resolved["targets"][0]["reason"]
        assert resolved["sync_resolved"] is True


async def test_pair_recovery_finds_sync_item_without_republishing(
    sec_db, tmp_path, refresh, monkeypatch, authenticated_client
):
    from pullbox.services import issue_file_metadata
    from pullbox.services.issue_file_metadata_recovery import recover_file_metadata_jobs

    async def interrupted(*args, **kwargs):
        raise OSError("interrupted accounting")

    async with prepared(sec_db, tmp_path) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
        with monkeypatch.context() as stopped:
            stopped.setattr(issue_file_metadata, "finalize_archive_publication", interrupted)
            report = await refresh(sid)
            assert report["counts"] == {"attention": 1}, report["targets"]
        published = (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns)
        await recover_file_metadata_jobs(sec_db)
        resumed = (
            await authenticated_client.get(f"/api/v1/series/{sid}/metadata-propagation/job")
        ).json()
        assert resumed["job"]["state"] == "COMPLETED", resumed
        assert published == (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns)


async def test_refresh_can_fill_a_missing_year_while_updating_an_aligned_title(
    sec_db, tmp_path, refresh, monkeypatch
):
    async def new_title(session, sid, *, defer_unverified, link_metron_ids, locg, stepwise=False):
        assert locg is None
        assert defer_unverified and link_metron_ids
        series = await session.get(Series, sid)
        series.title = "Updated title"
        await session.flush()
        return metadata_series_refresh.SeriesCatalogRefresh(series, ())

    monkeypatch.setattr(metadata_series_refresh, "refresh_series_catalog_from_sources", new_title)
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        with ZipFile(staged.path) as source, ZipFile(path, "w") as z:
            for entry in source.namelist():
                content = source.read(entry)
                if entry == "MetronInfo.xml":
                    assert b"<StartYear>1992</StartYear>" in content
                    content = content.replace(b"<StartYear>1992</StartYear>", b"")
                z.writestr(entry, content)
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        result = await refresh(sid)
        assert result["counts"] == {"written": 1}, result["targets"]
        with ZipFile(path) as z:
            assert fromstring(z.read("MetronInfo.xml")).findtext("Series/StartYear") == "1992"
            assert fromstring(z.read("ComicInfo.xml")).findtext("Series") == "Updated title"
