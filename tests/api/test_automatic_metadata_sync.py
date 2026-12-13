"""Automatic file synchronization must prove existing values before filling gaps."""

from datetime import UTC, datetime
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from sqlalchemy import select

from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.config import SystemConfig
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.metadata_sources import MetadataFetch, MetadataPage, SourceStatus
from pullbox.services import metadata_series_refresh
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.utilities import router as utilities
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_metadata_sources_api import csrf, policy
from tests.api.test_series_metadata_propagation import queue as queue
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.unit.test_metadata_source_reads import issue_row

pytest_plugins = ["conftest_security"]


@pytest.fixture
def refresh(authenticated_client, queue, monkeypatch):
    async def unchanged(session, series_id, *, defer_unverified):
        assert defer_unverified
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
            assert issue.description == "Existing story" and issue.page_count == 32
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
                assert report["counts"] == {"current": 1}, report["targets"]
            else:
                assert not linked
                assert report["counts"] == {"attention": 1}
        assert original == (path.read_bytes(), path.stat().st_mtime_ns)


@pytest.mark.parametrize("changed", [False, True])
async def test_issue_refresh_rechecks_missing_document_before_write(
    sec_db, authenticated_client, queue, monkeypatch, tmp_path, changed
):
    import pullbox.api.v1.issue_metadata_links as api
    from pullbox.schemas.issue_metadata_links import IssueRefreshRead

    async def unchanged(session, ident, **kwargs):
        return IssueRefreshRead(issue_id=ident, outcomes=[])

    monkeypatch.setattr(api, "refresh_issue_from_sources", unchanged)
    monkeypatch.setattr(api, "_get_manager", lambda: queue)
    monkeypatch.setattr(api, "_schedule_dispatch", lambda manager: None)
    async with prepared(
        sec_db,
        tmp_path,
        comicinfo="<ComicInfo><Number>50-X</Number><Summary>Original</Summary></ComicInfo>",
    ) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
        result = await authenticated_client.post(
            f"/api/v1/issues/{iid}/refresh-metadata", headers=csrf(authenticated_client)
        )
        assert result.json()["file_sync"] == "queued", result.text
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
    async def new_title(session, sid, *, defer_unverified):
        assert defer_unverified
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
