"""Embedded IDs are leads, never sufficient proof of a provider match."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from zipfile import ZipFile

import pytest
from sqlalchemy import select

import pullbox.api.v1.issue_metadata_links as utilities
from pullbox.core.metadata_identity import ExternalIdentityRef
from pullbox.core.metadata_identity import IdentityNamespace as Namespace
from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.config import SystemConfig
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.metadata_sources import (
    MetadataFetch,
    MetadataPage,
    ProviderSeriesRead,
    SourceStatus,
)
from pullbox.services.archive_metadata_rendering import ArchiveMetadataRenderError
from pullbox.services.issue_file_metadata import prepare_file_metadata
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_sync_identity import verify_embedded_issue
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_metadata_sources_api import csrf
from tests.api.test_series_metadata_propagation import queue as queue
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.unit.test_metadata_source_reads import issue_row

pytest_plugins = ["conftest_security"]


@asynccontextmanager
async def imported(factory, tmp_path):
    async with prepared(factory, tmp_path) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        fid = plan.target.binding.library_file_id
        with ZipFile(staged.path) as source, ZipFile(path, "w") as output:
            for entry in source.namelist():
                data = source.read(entry)
                if entry == "MetronInfo.xml":
                    data = data.replace(
                        b"</IDS>",
                        b'<ID source="Comic Vine">12345</ID>'
                        b'<ID source="Grand Comics Database">777</ID></IDS>',
                    )
                output.writestr(entry, data)
        async with factory.begin() as s:
            s.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            for model, link, local, column, cv in (
                (Series, SeriesExternalIdentity, sid, SeriesExternalIdentity.series_id, 1234),
                (Issue, IssueExternalIdentity, iid, IssueExternalIdentity.issue_id, 12345),
            ):
                (await s.get(model, local)).comicvine_id = cv
                claim = await s.scalar(select(link).where(column == local))
                claim.identity_namespace = "comicvine"
                claim.external_id = str(cv)
            file = await s.get(LibraryFile, fid)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        yield path, sid, iid, fid


async def test_linked_base_issue_opens_despite_a_previous_variant_observation(
    authenticated_client, sec_db, tmp_path
):
    from pullbox.models.metadata_baseline import IssueMetadataBaseline
    from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues

    async with prepared(sec_db, tmp_path) as (path, _, plan):
        state = plan.target.binding.metadata
        issue = state.issues[0]
        prior = MetadataSnapshot(
            entity_kind=Kind.ISSUE,
            identities=issue.identities,
            observed_identities=(ExternalIdentityRef(Namespace.GCD, Kind.ISSUE, "2825506"),),
            values=MetadataValues(issue_number_text="50-X"),
        )
        claim = dict(
            identity_namespace="gcd", verification_state="verified", evidence_kind="provider_result"
        )
        async with sec_db.begin() as session:
            session.add_all(
                [
                    IssueMetadataBaseline(
                        issue_id=issue.local_id, revision=1, snapshot_json=prior.model_dump_json()
                    ),
                    SeriesExternalIdentity(
                        series_id=state.series.local_id, external_id="234549", **claim
                    ),
                    IssueExternalIdentity(issue_id=issue.local_id, external_id="2819807", **claim),
                ]
            )
        before = path.read_bytes(), path.stat().st_mtime_ns
        url = f"/api/v1/issues/{issue.local_id}"
        client = authenticated_client
        links = await client.get(url + "/metadata-links")
        assert links.status_code == 200, links.text
        assert {link["external_id"] for link in links.json()["identities"]} == {"42", "2819807"}
        library = await client.get(url + "/metadata-editor/library")
        assert library.status_code == 200, library.text
        preview = await client.post(
            url + "/metadata-editor/preview",
            json={"edits": {}, "library_revision": library.json()["revision"]},
            headers=csrf(client),
        )
        assert preview.status_code == 200, preview.text
        assert not preview.json().get("provider_ids")
        assert before == (path.read_bytes(), path.stat().st_mtime_ns)
        async with sec_db() as session:
            saved = await session.scalar(
                select(IssueMetadataBaseline).where(
                    IssueMetadataBaseline.issue_id == issue.local_id
                )
            )
            assert saved.revision == 1 and saved.snapshot_json == prior.model_dump_json()


def providers(monkeypatch, case):
    def result(data):
        return MetadataFetch(status=SourceStatus.OK, data=data)

    async def series(self, source, external_id):
        assert (source, external_id) in {(Source.METRON_API, "12"), (Source.GCD_LOCAL, "88")}
        links = [
            ExternalIdentityRef(
                Namespace.COMICVINE, Kind.SERIES, "999" if case == "series" else "1234"
            ),
            ExternalIdentityRef(Namespace.GCD, Kind.SERIES, "88"),
        ]
        return result(
            ProviderSeriesRead(
                source=source,
                identity_namespace=source.identity_namespace,
                external_id=external_id,
                title="Example",
                year_start=1992,
                cross_identities=links if source == Source.METRON_API else [],
            )
        )

    def row(source):
        metron = source == Source.METRON_API
        return issue_row(
            source=source,
            identity_namespace=source.identity_namespace,
            external_id="42" if metron else ("999" if case == "wrong_gcd" else "777"),
            series_external_id="12" if metron else "88",
            issue_number_text="50-X",
        )

    async def catalog(self, source, external_id, *, page=1):
        assert page == 1 and row(source).series_external_id == external_id
        rows = [row(source)]
        if case == "duplicate" and source == Source.GCD_LOCAL:
            rows.append(row(source).model_copy(update={"external_id": "789"}))
        return result(MetadataPage(results=rows, total=len(rows)))

    async def detail(self, source, external_id):
        assert (source, external_id) == (Source.METRON_API, "42")
        data = row(source)
        data.cross_identities = [
            ExternalIdentityRef(
                Namespace.COMICVINE, Kind.ISSUE, "999" if case == "issue" else "12345"
            ),
            ExternalIdentityRef(Namespace.GCD, Kind.ISSUE, "777"),
        ]
        return result(data)

    monkeypatch.setattr(MetadataSourceRegistry, "series", series)
    monkeypatch.setattr(MetadataSourceRegistry, "issues", catalog)
    monkeypatch.setattr(MetadataSourceRegistry, "issue", detail)
    monkeypatch.setattr(
        MetadataSourceRegistry,
        "_unavailable",
        lambda self, source, **kw: source not in (Source.METRON_API, Source.GCD_LOCAL),
    )


@pytest.mark.parametrize(
    "case", ["exact", "wrong_gcd", "duplicate", "series", "issue", "series_batch"]
)
async def test_verify_independent_providers(sec_db, tmp_path, monkeypatch, case):
    providers(monkeypatch, case)
    async with imported(sec_db, tmp_path) as (path, sid, iid, fid):
        before = path.read_bytes(), path.stat().st_mtime_ns
        async with sec_db() as session:
            complete = await verify_embedded_issue(
                session, sid, iid, fid, allow_parent_links=case != "series_batch"
            )
        assert complete is (case == "exact")
        async with sec_db() as s:
            for model, column, key in [
                (SeriesExternalIdentity, SeriesExternalIdentity.series_id, sid),
                (IssueExternalIdentity, IssueExternalIdentity.issue_id, iid),
            ]:
                actual = {
                    r.identity_namespace: r.external_id
                    for r in await s.scalars(
                        select(model).where(column == key, model.verification_state == "verified")
                    )
                }
                parent = model is SeriesExternalIdentity
                expected = {"comicvine": "1234" if parent else "12345"}
                if case not in ("series", "issue", "series_batch"):
                    expected["metron"] = "12" if parent else "42"
                if case == "exact":
                    expected["gcd"] = "88" if parent else "777"
                assert actual == expected
        assert before == (path.read_bytes(), path.stat().st_mtime_ns)


@pytest.mark.parametrize("case", ["exact", "wrong_gcd"])
async def test_multiple_ids_with_previously_verified_series(sec_db, tmp_path, monkeypatch, case):
    providers(monkeypatch, case)
    async with imported(sec_db, tmp_path) as (path, sid, iid, fid):
        before = path.read_bytes()
        async with sec_db.begin() as session:
            for ns, native_id in (("metron", "12"), ("gcd", "88")):
                session.add(
                    SeriesExternalIdentity(
                        series_id=sid,
                        identity_namespace=ns,
                        external_id=native_id,
                        verification_state="verified",
                        evidence_kind="provider_result",
                    )
                )
        async with sec_db() as session:
            assert (
                await verify_embedded_issue(session, sid, iid, fid, allow_parent_links=False)
            ) is (case == "exact")
        async with sec_db() as session:
            ids = {
                row.external_id
                for row in await session.scalars(
                    select(IssueExternalIdentity).where(IssueExternalIdentity.issue_id == iid)
                )
            }
            assert ids == ({"12345", "42", "777"} if case == "exact" else {"12345", "42"})
        assert before == path.read_bytes()


async def test_provider_id_review_requires_confirmed_link_and_exact_file(
    authenticated_client, sec_db, tmp_path, monkeypatch, queue
):
    providers(monkeypatch, "wrong_gcd")
    monkeypatch.setattr(utilities, "_get_manager", lambda: queue)
    monkeypatch.setattr(utilities, "_schedule_dispatch", lambda manager: None)
    client = authenticated_client
    headers = csrf(client)
    async with imported(sec_db, tmp_path) as (path, sid, iid, fid):
        async with sec_db() as session:
            assert not await verify_embedded_issue(session, sid, iid, fid)
        endpoint = f"/api/v1/issues/{iid}/metadata-editor"

        async def open_editor():
            revision = (await client.get(endpoint + "/library")).json()["revision"]
            body = {"library_revision": revision, "edits": {}}
            response = await client.post(endpoint + "/preview", json=body, headers=headers)
            assert response.status_code == 200, response.text
            data = response.json()
            assert not data["ready"]
            assert data["provider_ids"][0]["embedded"] == "777"
            return data, dict(
                body,
                file_revision=data["editor_file_revision"],
                sync_file=True,
                correct_provider_id=True,
            )

        initial, approval = await open_editor()
        assert initial["provider_ids"][0]["linked"] is None
        assert (
            await client.post(endpoint + "/preview", json=approval, headers=headers)
        ).status_code == 409
        async with sec_db.begin() as s:
            for model, kwargs, ext in [
                (SeriesExternalIdentity, {"series_id": sid}, "88"),
                (IssueExternalIdentity, {"issue_id": iid}, "999"),
            ]:
                s.add(
                    model(
                        **kwargs,
                        identity_namespace="gcd",
                        external_id=ext,
                        verification_state="verified",
                        evidence_kind="provider_result",
                    )
                )
        assert (
            await client.post(endpoint + "/preview", json=approval, headers=headers)
        ).status_code == 409
        before = path.read_bytes()
        linked, approval = await open_editor()
        assert linked["provider_ids"][0]["linked"] == "999"
        assert linked["provider_ids"][0]["correctable"]
        assert not linked["provider_ids"][0]["removable"]
        removal = dict(approval, correct_provider_id=False, remove_provider_id=True)
        rejected = await client.post(endpoint + "/preview", json=removal, headers=headers)
        assert rejected.status_code == 409
        assert (
            await client.post(
                endpoint + "/preview",
                json=dict(approval, series_choices={"series.title": "library"}),
                headers=headers,
            )
        ).status_code == 422
        preview = await client.post(endpoint + "/preview", json=approval, headers=headers)
        assert preview.status_code == 200, preview.text
        data = preview.json()
        assert data["ready"] and not data["editor_direct_save"]
        assert [(change["before"], change["after"]) for change in data["changes"]] == [
            ("777", "999")
        ]
        assert before == path.read_bytes()
        stale = dict(approval, review_key=data["review_key"])
        with ZipFile(path, "a") as archive:
            archive.writestr("extra.jpg", b"not metadata")
        assert (
            await client.post(endpoint + "/write", json=stale, headers=headers)
        ).status_code == 409
        async with sec_db.begin() as s:
            file = await s.get(LibraryFile, fid)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        with ZipFile(path) as archive:
            original = {name: archive.read(name) for name in archive.namelist()}
        _, approval = await open_editor()
        preview = await client.post(endpoint + "/preview", json=approval, headers=headers)
        approved = await client.post(
            endpoint + "/write",
            json=dict(approval, review_key=preview.json()["review_key"]),
            headers=headers,
        )
        assert approved.status_code == 202, approved.text
        await queue.dispatch_next()
        with ZipFile(path) as archive:
            after = {name: archive.read(name) for name in archive.namelist()}
        original["MetronInfo.xml"] = original["MetronInfo.xml"].replace(b">777</ID>", b">999</ID>")
        assert after == original


BAD_ID = b'<ID source="Grand Comics Database" primary="true">4000</ID>'


@asynccontextmanager
async def invalid_primary(factory, tmp_path, *, ids=BAD_ID, publisher=b"", parent=True):
    async with imported(factory, tmp_path) as (path, _, iid, fid):
        marker = b"[cv_vol_id:1234]" if parent else b""
        docs = {
            "page.jpg": b"unchanged page",
            "extras/MetronInfo.xml": b"nested copy",
            "ComicInfo.xml": (
                b"<ComicInfo><Series>Example</Series><Number>50-X</Number>"
                b"<Notes>" + marker + b"</Notes>"
                b"<Web>https://comicvine.gamespot.com/example/4000-12345/</Web></ComicInfo>"
            ),
            "MetronInfo.xml": (
                b"<MetronInfo>\n<IDS><!-- keep -->\n"
                + ids
                + b"\n</IDS>"
                + publisher
                + b"<Series><Name>Example</Name></Series><Number>50-X</Number>"
                b"<Summary>Original summary.</Summary></MetronInfo>"
            ),
        }
        with ZipFile(path, "w") as output:
            for name, data in docs.items():
                output.writestr(name, data)
        async with factory.begin() as session:
            file = await session.get(LibraryFile, fid)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        yield path, iid, fid, docs


async def test_removing_unlinked_primary_is_separate_reviewed_file_only_change(
    authenticated_client, sec_db, tmp_path, monkeypatch, queue
):
    monkeypatch.setattr(utilities, "_get_manager", lambda: queue)
    monkeypatch.setattr(utilities, "_schedule_dispatch", lambda manager: None)
    client = authenticated_client
    headers = csrf(client)
    async with invalid_primary(sec_db, tmp_path) as (path, iid, fid, docs):
        endpoint = f"/api/v1/issues/{iid}/metadata-editor"
        original = path.read_bytes()
        async with sec_db() as session:
            with pytest.raises(ArchiveMetadataRenderError, match="unverified_identity"):
                await prepare_file_metadata(session, iid, automatic_pair=True)
        library = (await client.get(endpoint + "/library")).json()
        body = {"edits": {}, "library_revision": library["revision"]}
        opened = await client.post(endpoint + "/preview", json=body, headers=headers)
        assert opened.status_code == 200, opened.text
        data = opened.json()
        row = data["provider_ids"][0]
        assert row["primary"] and row["removable"] and row["embedded"] == "4000"
        assert not row["correctable"]
        assert not data["ready"]
        request = dict(
            body,
            sync_file=True,
            file_revision=data["editor_file_revision"],
            remove_provider_id=True,
        )
        for extra in (
            {"correct_provider_id": True},
            {"series_choices": {"series.title": "library"}},
        ):
            invalid = await client.post(
                endpoint + "/preview", json=request | extra, headers=headers
            )
            assert invalid.status_code == 422
        preview = await client.post(endpoint + "/preview", json=request, headers=headers)
        assert preview.status_code == 200, preview.text
        plan = preview.json()
        assert plan["ready"] and not plan["editor_direct_save"]
        assert plan["changes"] == [
            {"document": "MetronInfo.xml", "field": "GCD issue ID", "before": "4000", "after": None}
        ]
        assert original == path.read_bytes()
        approval = dict(request, review_key=plan["review_key"])
        stale = await client.post(
            endpoint + "/write", json=dict(approval, file_revision="0" * 64), headers=headers
        )
        assert stale.status_code == 409
        assert original == path.read_bytes()
        approved = await client.post(endpoint + "/write", json=approval, headers=headers)
        assert approved.status_code == 202, approved.text
        await queue.dispatch_next()
        docs["MetronInfo.xml"] = docs["MetronInfo.xml"].replace(BAD_ID, b"")
        with ZipFile(path) as source:
            assert {name: source.read(name) for name in source.namelist()} == docs
        async with sec_db() as session:
            assert (await session.get(LibraryFile, fid)).file_hash == sha256(
                path.read_bytes()
            ).hexdigest()
            links = await session.scalars(
                select(IssueExternalIdentity).where(IssueExternalIdentity.issue_id == iid)
            )
            assert [(r.identity_namespace, r.external_id) for r in links] == [
                ("comicvine", "12345")
            ]
        assert (await client.get(endpoint + "/library")).json()["revision"] == library["revision"]
        assert (
            await client.post(endpoint + "/write", json=approval, headers=headers)
        ).status_code == 409


@pytest.mark.parametrize(
    "options",
    [
        {"publisher": b'<Publisher id="7"><Name>Other</Name></Publisher>'},
        {"ids": BAD_ID + b'<ID source="Grand Comics Database">4000</ID>'},
        {"ids": BAD_ID + b'<ID source="Comic Vine">12345</ID>'},
        {"ids": BAD_ID + b"<!-- " + BAD_ID + b" -->"},
        {"ids": BAD_ID + b'<ID source="Metron">42</ID>'},
        {"parent": False},
    ],
)
async def test_unlinked_id_removal_fails_closed(authenticated_client, sec_db, tmp_path, options):
    client = authenticated_client
    async with invalid_primary(sec_db, tmp_path, **options) as (path, iid, _, _):
        before = path.read_bytes()
        endpoint = f"/api/v1/issues/{iid}/metadata-editor"
        revision = (await client.get(endpoint + "/library")).json()["revision"]
        body = dict(library_revision=revision, edits={})
        opened = await client.post(endpoint + "/preview", json=body, headers=csrf(client))
        assert opened.status_code == 200, opened.text
        data = opened.json()
        assert not any(r["removable"] for r in data["provider_ids"])
        request = dict(
            body,
            file_revision=data["editor_file_revision"],
            sync_file=True,
            remove_provider_id=True,
        )
        refused = await client.post(endpoint + "/preview", json=request, headers=csrf(client))
        assert refused.status_code == 409
        assert path.read_bytes() == before
