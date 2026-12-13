"""An unproven secondary ID is not a conflict with the verified library file."""

from datetime import UTC, datetime
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from sqlalchemy import select

from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.config import SystemConfig
from pullbox.models.library import LibraryRoot
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.metadata_sources import MetadataFetch, MetadataPage, SourceStatus
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_series_refresh_state import read_series_refresh_state
from pullbox.utilities import router as utilities
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_metadata_sources_api import csrf, policy
from tests.api.test_series_metadata_propagation import queue as queue
from tests.unit.test_metadata_discovery import row
from tests.unit.test_metadata_source_reads import issue_row

pytest_plugins = ["conftest_security"]

CV = ("1141990", "1148420", "1152771", "1155850", "1159185")
METRON = ("153398", "156312", "158309", "158310", "159991")


@pytest.mark.parametrize("scenario", ["missing", "conflicting", "owned_elsewhere"])
async def test_interactive_refresh_keeps_unproven_match_out_of_file_sync(
    authenticated_client, sec_db, tmp_path, queue, monkeypatch, scenario
):
    client = authenticated_client
    monkeypatch.setattr(utilities, "_get_manager", lambda: queue)
    monkeypatch.setattr(utilities, "_schedule_dispatch", lambda manager: None)
    configured = await client.put(
        "/api/v1/metadata/sources/metron_api",
        json=policy(credential="synthetic-token"),
        headers=csrf(client),
    )
    assert configured.status_code == 200
    root_path = tmp_path / "managed"
    root_path.mkdir()
    path = root_path / "Circus Maximus 002.cbz"
    with ZipFile(path, "w") as archive:
        archive.writestr("page.jpg", b"page bytes")
        archive.writestr(
            "ComicInfo.xml",
            "<ComicInfo><Series>Circus Maximus</Series><Number>2</Number>"
            "<Notes>[cv_vol_id:168208]</Notes><Summary>File summary</Summary></ComicInfo>",
        )
    original = path.read_bytes()
    async with sec_db.begin() as session:
        root = LibraryRoot(name="Managed", path=str(root_path))
        series = Series(
            title="Circus Maximus",
            sort_title="Circus Maximus",
            year_start=2025,
            comicvine_id=168208,
            issue_count=5,
        )
        session.add_all(
            [
                root,
                series,
                SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"),
            ]
        )
        await session.flush()
        sid = series.id
        for namespace, external_id in (("comicvine", "168208"), ("metron", "13267")):
            session.add(
                SeriesExternalIdentity(
                    series_id=sid,
                    identity_namespace=namespace,
                    external_id=external_id,
                    verification_state="verified",
                    evidence_kind="provider_result",
                )
            )
        issues = [
            Issue(series_id=sid, issue_number=n, issue_number_text=str(n), comicvine_id=int(cv))
            for n, cv in enumerate(CV, 1)
        ]
        session.add_all(issues)
        await session.flush()
        for issue, cv in zip(issues, CV, strict=True):
            session.add(
                IssueExternalIdentity(
                    issue_id=issue.id,
                    identity_namespace="comicvine",
                    external_id=cv,
                    verification_state="verified",
                    evidence_kind="provider_result",
                )
            )
        session.add(
            IssueExternalIdentity(
                issue_id=issues[3].id,
                identity_namespace="metron",
                external_id=METRON[3],
                verification_state="verified",
                evidence_kind="provider_result",
            )
        )
        iid = issues[1].id
        session.add(
            LibraryFile(
                library_root_id=root.id,
                issue_id=iid,
                file_name=path.name,
                file_path=str(path),
                file_format="cbz",
                file_size=path.stat().st_size,
                file_modified_at=datetime.fromtimestamp(path.stat().st_mtime, UTC),
            )
        )
        if scenario == "owned_elsewhere":
            other = Series(title="Other", sort_title="Other")
            session.add(other)
            await session.flush()
            owner = Issue(series_id=other.id, issue_number=2, issue_number_text="2")
            session.add(owner)
            await session.flush()
            session.add(
                IssueExternalIdentity(
                    issue_id=owner.id,
                    identity_namespace="metron",
                    external_id=METRON[1],
                    verification_state="verified",
                    evidence_kind="provider_result",
                )
            )

    rows = [
        issue_row(
            external_id=external,
            series_external_id="13267",
            issue_number_text=str(i),
            issue_number_key=str(i),
            title=f"Metron title {i}",
        )
        for i, external in enumerate(METRON, 1)
    ]

    async def profile(self, source, external_id, **kwargs):
        if source != MetadataSource.METRON_API:
            return MetadataFetch(status=SourceStatus.NOT_FOUND)
        return MetadataFetch(
            status=SourceStatus.OK,
            data=row(source, external_id, "Circus Maximus").model_copy(
                update={"issue_count": 5, "year_start": 2025}
            ),
        )

    async def catalog(self, source, external_id, **kwargs):
        assert source == MetadataSource.METRON_API
        return MetadataFetch(status=SourceStatus.OK, data=MetadataPage(results=rows, total=5))

    supplied = False

    async def detail(self, source, external_id, **kwargs):
        index = METRON.index(external_id)
        cv = CV[index]
        if index == 1 and not supplied:
            cv = CV[0] if scenario == "conflicting" else None
        cross = (
            [ExternalIdentityRef(IdentityNamespace.COMICVINE, MetadataEntityKind.ISSUE, cv)]
            if cv
            else []
        )
        return MetadataFetch(
            status=SourceStatus.OK, data=rows[index].model_copy(update={"cross_identities": cross})
        )

    monkeypatch.setattr(MetadataSourceRegistry, "series", profile)
    monkeypatch.setattr(MetadataSourceRegistry, "issues", catalog)
    monkeypatch.setattr(MetadataSourceRegistry, "issue", detail)
    url = f"/api/v1/series/{sid}"
    response = await client.post(url + "/refresh", headers=csrf(client))
    if scenario != "missing":
        assert response.status_code == 409, response.text
        assert (await client.get(url + "/metadata-propagation/job")).json()["job"] is None
        assert path.read_bytes() == original
        return
    assert response.status_code == 200, response.text
    notices = " ".join(response.json()["notices"])
    assert "#2" in notices and "156312" in notices and "Link provider" in notices
    await queue.dispatch_next()
    report = (await client.get(url + "/metadata-propagation/job")).json()
    assert report["counts"] == {"written": 1}, report
    async with sec_db() as session:
        current = await read_series_refresh_state(session, sid)
        assert not any(c.source == MetadataSource.METRON_API for c in current.checkpoints)
        linked = set(
            await session.scalars(
                select(IssueExternalIdentity.external_id).where(
                    IssueExternalIdentity.identity_namespace == "metron"
                )
            )
        )
        assert linked == set(METRON) - {"156312"}
        assert len(current.issues) == 5
        issue = await session.get(Issue, iid)
        assert (
            issue.comicvine_id == 1148420
            and not issue.title
            and issue.description == "File summary"
        )
    with ZipFile(path) as archive:
        assert archive.read("page.jpg") == b"page bytes"
        for doc in ("ComicInfo.xml", "MetronInfo.xml"):
            assert fromstring(archive.read(doc)).findtext("Summary") == "File summary"
            assert b"156312" not in archive.read(doc) and b"Metron title 2" not in archive.read(doc)

    supplied = True
    refreshed = await client.post(url + "/refresh", headers=csrf(client))
    assert refreshed.status_code == 200, refreshed.text
    assert not any("156312" in item for item in refreshed.json()["notices"])
    async with sec_db() as session:
        current = await read_series_refresh_state(session, sid)
        assert any(c.source == MetadataSource.METRON_API for c in current.checkpoints)
        owner = await session.scalar(
            select(IssueExternalIdentity.issue_id).where(
                IssueExternalIdentity.identity_namespace == "metron",
                IssueExternalIdentity.external_id == "156312",
            )
        )
        assert owner == iid and len(current.issues) == 5
