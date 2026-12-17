"""Operator-scoped unlink: preview is read only and the exact proof is single use."""

import json
from datetime import UTC, datetime, timedelta
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.models import Issue, LibraryFile
from pullbox.models.creator import Creator, IssueCreator
from pullbox.models.issue import IssueAppearance, IssueRating
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueIdentityEvent,
    SeriesExternalIdentity,
)
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.schemas.metadata_snapshot import (
    FieldOrigin,
    MetadataSnapshot,
    MetadataValues,
    field_domain,
)
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.services.metadata_baselines import (
    MetadataBaselineWrite,
    load_metadata_baseline,
    save_metadata_baselines,
)
from pullbox.services.metadata_credits import write_issue_credits
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_issue_metadata_links import issue_target as issue_target
from tests.api.test_issue_metadata_links import link, url
from tests.api.test_metadata_sources_api import csrf
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared

pytest_plugins = ["conftest_security"]


async def unlink(client, iid, key=None, *, namespace="metron", external_id="123"):
    action = "confirm" if key is not None else "preview"
    body = {"namespace": namespace, "external_id": external_id}
    if key is not None:
        body["review_key"] = key
    return await client.post(url(iid) + "/unlink/" + action, json=body, headers=csrf(client))


async def test_unlink_preview_stale_and_replay(authenticated_client, issue_target, sec_db):
    client, iid = authenticated_client, issue_target
    await link(client, iid)
    preview = await unlink(client, iid)
    assert preview.status_code == 200, preview.text
    assert preview.json()["file_name"] is None
    key = preview.json()["review_key"]
    async with sec_db.begin() as db:
        assert await db.scalar(select(IssueExternalIdentity))
        (await db.get(Issue, iid)).title = "New local title"
    assert (await unlink(client, iid, key)).status_code == 409
    assert (await unlink(client, iid, key, external_id="99")).status_code == 409
    fresh = (await unlink(client, iid)).json()
    result = await unlink(client, iid, fresh["review_key"])
    assert result.status_code == 200, result.text
    assert (await unlink(client, iid, fresh["review_key"])).status_code == 409
    async with sec_db() as db:
        assert not await db.scalar(select(IssueExternalIdentity))
        assert await db.scalar(select(SeriesExternalIdentity))
        assert await db.scalar(
            select(IssueIdentityEvent).where(IssueIdentityEvent.verification_state == "rejected")
        )
        assert (await db.get(Issue, iid)).title == "New local title"
    assert (await client.get(url(iid))).json()["identities"] == []


async def test_rejected_crosswalk_does_not_break_later_issue_refresh(
    authenticated_client, issue_target, sec_db, monkeypatch
):
    from pullbox.core.metadata_identity import ExternalIdentityRef, IdentityNamespace
    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from tests.unit.test_metadata_discovery import row
    from tests.unit.test_metadata_source_reads import issue_row

    client, iid = authenticated_client, issue_target
    await link(client, iid)

    async def profile(self, source, external_id):
        data = row(source, external_id)
        data.cross_identities = [
            ExternalIdentityRef(IdentityNamespace.GCD, MetadataEntityKind.SERIES, "600")
        ]
        return MetadataFetch(status=SourceStatus.OK, data=data)

    async def detail(self, source, external_id):
        data = issue_row(
            description="Fresh",
            cross_identities=[
                ExternalIdentityRef(IdentityNamespace.GCD, MetadataEntityKind.ISSUE, "601")
            ],
        )
        return MetadataFetch(status=SourceStatus.OK, data=data)

    monkeypatch.setattr(MetadataSourceRegistry, "series", profile)
    monkeypatch.setattr(MetadataSourceRegistry, "issue", detail)
    path = f"/api/v1/issues/{iid}/refresh-metadata"
    assert (await client.post(path, headers=csrf(client))).status_code == 200
    preview = await unlink(client, iid, namespace="gcd", external_id="601")
    assert preview.status_code == 200, preview.text
    result = await unlink(
        client, iid, preview.json()["review_key"], namespace="gcd", external_id="601"
    )
    assert result.status_code == 200, result.text
    refreshed = await client.post(path, headers=csrf(client))
    assert refreshed.status_code == 200, refreshed.text
    async with sec_db() as db:
        assert (await db.scalars(select(IssueExternalIdentity.external_id))).all() == ["123"]
        snapshot = (await load_metadata_baseline(db, MetadataEntityKind.ISSUE, iid)).snapshot
        assert not any(ref.external_id == "601" for ref in snapshot.observed_identities)


@pytest.mark.parametrize("provider", ["locg", "comicvine", "gcd", "metron"])
async def test_remove_from_both_documents_preserves_independent_metadata(
    authenticated_client, sec_db, tmp_path, provider
):
    from pullbox.core.archive_metadata import ArchiveMetadataFiles, MetadataFile
    from pullbox.core.metadata_identity import IdentityNamespace
    from pullbox.services.archive_metadata_rendering import render_archive_metadata
    from pullbox.services.series_metadata_propagation_preview import canonical_snapshot

    client = authenticated_client
    async with prepared(sec_db, tmp_path) as (path, _staged, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        sid = plan.target.binding.metadata.series.local_id
        async with sec_db.begin() as db:
            metron = await db.scalar(select(IssueExternalIdentity))
            metron.resource_url = "https://metron.cloud/issue/example-50/"
            from pullbox.models import Series

            (await db.get(Series, sid)).comicvine_id = 200
            issue = await db.get(Issue, iid)
            issue.comicvine_id = 201
            issue.description = "Wrong summary"
            issue.title = "Local title"
            for ns, identifier, parent, address in (
                ("locg", "101", "100", "https://leagueofcomicgeeks.com/comic/101/example-50"),
                ("comicvine", "201", "200", None),
                ("gcd", "301", "300", None),
            ):
                db.add(
                    SeriesExternalIdentity(
                        series_id=sid,
                        identity_namespace=ns,
                        verification_state="verified",
                        external_id=parent,
                        evidence_kind="user_selection",
                    )
                )
                db.add(
                    IssueExternalIdentity(
                        issue_id=iid,
                        identity_namespace=ns,
                        external_id=identifier,
                        verification_state="verified",
                        evidence_kind="user_selection",
                        resource_url=address,
                    )
                )
            await db.flush()
            state = await issue_editor_state(db, iid)
            before = canonical_snapshot(state.issues[0], MetadataEntityKind.ISSUE)
            series = canonical_snapshot(state.series, MetadataEntityKind.SERIES)
            src = {
                "locg": "locg",
                "gcd": "gcd_local",
                "comicvine": "comicvine_api",
                "metron": "metron_api",
            }[provider]
            before = before.model_copy(
                update={
                    "values": MetadataValues.model_validate(
                        {
                            **before.values.model_dump(),
                            "characters": ["Wrong character"],
                            "teams": ["Keep team"],
                            "prices": [{"country": "US", "amount": "4.99"}],
                        }
                    ),
                    "origins": tuple(
                        FieldOrigin(
                            field=key,
                            domain=field_domain(MetadataEntityKind.ISSUE, key),
                            observed_at=datetime.now(UTC),
                            user_override=key == "teams",
                            provider_managed=key != "teams",
                            copied_from=src,
                        )
                        for key in ("description", "characters", "prices", "teams")
                    ),
                }
            )
            await save_metadata_baselines(db, [MetadataBaselineWrite(iid, before)])
            target = next(ref for ref in before.identities if ref.namespace == provider)
            address = next(p.url for p in before.reference_pages if p.namespace == provider)
            pair = render_archive_metadata(
                series,
                before.model_copy(
                    update={
                        "origins": tuple(
                            o.model_copy(update={"user_override": True, "provider_managed": False})
                            for o in before.origins
                        )
                    }
                ),
                ArchiveMetadataFiles(MetadataFile("ComicInfo.xml"), MetadataFile("MetronInfo.xml")),
                reviewed_xml_fields=frozenset({"characters", "teams", "prices"}),
                primary_identity=next(
                    ref
                    for ref in before.identities
                    if ref.namespace
                    == (IdentityNamespace.METRON if provider == "locg" else provider)
                ),
            )
            with ZipFile(path, "w") as z:
                z.writestr("page.jpg", b"image")
                z.writestr("ComicInfo.xml", pair.comicinfo)
                z.writestr("MetronInfo.xml", pair.metroninfo)
            file = await db.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        preview = await unlink(client, iid, namespace=provider, external_id=target.external_id)
        assert preview.status_code == 200, preview.text
        assert preview.json()["documents"] == ["ComicInfo.xml", "MetronInfo.xml"]
        done = await unlink(
            client,
            iid,
            preview.json()["review_key"],
            namespace=provider,
            external_id=target.external_id,
        )
        assert done.status_code == 200, done.text
        with ZipFile(path) as z:
            assert z.read("page.jpg") == b"image"
            for name in preview.json()["documents"]:
                xml = z.read(name)
                assert b"Wrong summary" not in xml
                assert b"Wrong character" not in xml and b"4.99" not in xml
                assert b"Keep team" in xml
                assert address.encode() not in xml
                assert all(
                    p.url.encode() in xml for p in before.reference_pages if p.namespace != provider
                )
            if provider == "comicvine":
                assert b"cv_issue_id" not in z.read("ComicInfo.xml")
                assert b"cv_vol_id:200" in z.read("ComicInfo.xml")
        async with sec_db() as db:
            issue = await db.get(Issue, iid)
            assert issue.description is None and issue.title == "Local title"


@pytest.mark.parametrize("case", ["fresh", "stale", "wrong_parent", "wrong_issue", "wrong_number"])
async def test_preview_only_offers_exact_recent_alternatives(
    authenticated_client, issue_target, sec_db, monkeypatch, case
):
    from pullbox.core.metadata_identity import IdentityNamespace
    from pullbox.models.metadata_identity import IssueProviderObservation
    from pullbox.services import editor_observations, issue_unlink_library

    client, iid = authenticated_client, issue_target
    await link(client, iid)
    result = await client.post(f"/api/v1/issues/{iid}/refresh-metadata", headers=csrf(client))
    assert result.status_code == 200, result.text
    monkeypatch.setattr(issue_unlink_library, "locg_enabled", lambda: True)
    async with sec_db.begin() as db:
        sid = (await db.get(Issue, iid)).series_id
        db.add(
            SeriesExternalIdentity(
                series_id=sid,
                identity_namespace="locg",
                verification_state="verified",
                external_id="80",
                evidence_kind="user_selection",
            )
        )
        db.add(
            IssueExternalIdentity(
                issue_id=iid,
                identity_namespace="locg",
                external_id="81",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        await db.flush()
        bindings = await editor_observations.issue_bindings(db, iid, sid)
        await editor_observations.store(
            db,
            IssueProviderObservation,
            bindings[IdentityNamespace.LOCG],
            "locg",
            {
                "issue_id": "82" if case == "wrong_issue" else "81",
                "parent_id": "99" if case == "wrong_parent" else "80",
                "number": "51" if case == "wrong_number" else "50-X",
                "detail": {"description": "Replacement summary", "price": "$5.99"},
            },
            datetime.now(UTC) - timedelta(days=40 if case == "stale" else 0),
        )
    preview = await unlink(client, iid)
    assert preview.status_code == 200, preview.text
    assert ("description" in preview.json()["replaced"]) == (case == "fresh")
    if case == "fresh":
        assert preview.json()["replacements"] == [
            {"field": "description", "value": "Replacement summary", "source": "LOCG"}
        ]
    done = await unlink(client, iid, preview.json()["review_key"])
    assert done.status_code == 200, done.text
    async with sec_db() as db:
        assert (await db.get(Issue, iid)).description == (
            "Replacement summary" if case == "fresh" else None
        )


async def test_explicit_unlink_cleans_only_attributed_data(
    authenticated_client, issue_target, sec_db
):
    client, iid = authenticated_client, issue_target
    await link(client, iid)
    now = datetime.now(UTC)
    async with sec_db.begin() as db:
        member = (await issue_editor_state(db, iid)).issues[0]
        values = MetadataValues.model_validate(
            {
                **member.values.model_dump(),
                "characters": ["One", "Two"],
                "credits": [{"name": "A Writer", "role": "Writer"}],
                "community_rating": "4.00",
            }
        )
        origins = tuple(
            FieldOrigin(
                field=k,
                domain=field_domain(MetadataEntityKind.ISSUE, k),
                observed_at=now,
                provider_managed=k != "title",
                user_override=k == "title",
                copied_from=MetadataSource.METRON_API,
            )
            for k in ("title", "characters", "credits", "community_rating")
        )
        snapshot = MetadataSnapshot(
            entity_kind=MetadataEntityKind.ISSUE,
            identities=member.identities,
            values=values,
            origins=origins,
        )
        await write_issue_credits(db, {iid: values.credits})
        await save_metadata_baselines(
            db, [MetadataBaselineWrite(iid, snapshot, member.baseline_revision)]
        )
        for key in ("123", "456"):
            db.add(
                Entry(
                    provider_name="metron_api",
                    cache_kind="source-read-v1",
                    cache_key=key,
                    request={"operation": "issue_details", "external_id": key},
                    payload={},
                    fetched_at=now,
                    expires_at=now + timedelta(days=1),
                )
            )
    preview = await unlink(client, iid)
    assert preview.status_code == 200, preview.text
    assert preview.json()["preserved"] == ["title"]
    assert set(preview.json()["cleared"]) == {"characters", "credits", "community_rating"}
    async with sec_db() as db:
        assert await db.scalar(select(IssueCreator))
        assert await db.scalar(select(IssueAppearance))
        assert await db.scalar(select(IssueRating))
    result = await unlink(client, iid, preview.json()["review_key"])
    assert result.status_code == 200, result.text
    async with sec_db() as db:
        assert not await db.scalar(select(IssueCreator))
        assert await db.scalar(select(Creator))
        assert not await db.scalar(select(IssueAppearance))
        assert not await db.scalar(select(IssueRating))
        assert (
            await db.scalars(select(Entry.cache_key).where(Entry.provider_name == "metron_api"))
        ).all() == ["456"]
        baseline = await load_metadata_baseline(db, MetadataEntityKind.ISSUE, iid)
        assert baseline.snapshot.values.title == "My manual title"
        assert baseline.snapshot.origins[0].user_override
        assert baseline.snapshot.origins[0].copied_from is None


async def test_unlink_metron_only_cascades_exclusive_matches(
    authenticated_client, issue_target, sec_db
):
    client, iid = authenticated_client, issue_target
    await link(client, iid)
    async with sec_db.begin() as db:
        issue = await db.get(Issue, iid)
        for ns, kind in (("gcd", "user_selection"), ("comicvine", "provider_crosswalk")):
            db.add(
                SeriesExternalIdentity(
                    series_id=issue.series_id,
                    identity_namespace=ns,
                    verification_state="verified",
                    external_id="80",
                    evidence_kind="user_selection",
                )
            )
            db.add(
                IssueExternalIdentity(
                    issue_id=iid,
                    identity_namespace=ns,
                    external_id="81",
                    verification_state="verified",
                    evidence_kind=kind,
                    evidence_locator=json.dumps(
                        {
                            "origin": {
                                "source_identity": {
                                    "namespace": "metron",
                                    "external_id": "123",
                                    "entity_kind": "issue",
                                }
                            }
                        }
                    ),
                )
            )
        issue.comicvine_id = 81
    result = await unlink(client, iid)
    assert result.status_code == 200, result.text
    assert [r["namespace"] for r in result.json()["removed"]] == ["metron", "comicvine"]
    done = await unlink(client, iid, result.json()["review_key"])
    assert done.status_code == 200, done.text
    async with sec_db() as db:
        assert (await db.get(Issue, iid)).comicvine_id is None
        assert (await db.scalars(select(IssueExternalIdentity.identity_namespace))).all() == ["gcd"]
        assert len((await db.scalars(select(SeriesExternalIdentity))).all()) == 3


async def test_unlink_requires_operator_and_no_client_projection(
    authenticated_client, unauthenticated_client, issue_target
):
    for action in ("preview", "confirm"):
        path = url(issue_target) + "/unlink/" + action
        body = {"namespace": "metron", "external_id": "123"}
        if action == "confirm":
            body.update(review_key="a" * 64)
        assert (await authenticated_client.post(path, json=body)).status_code == 403
        assert (await unauthenticated_client.post(path, json=body)).status_code in (401, 403)
        res = await authenticated_client.post(
            path, json={**body, "cleared": ["title"]}, headers=csrf(authenticated_client)
        )
        assert res.status_code == 422


@pytest.mark.parametrize("case", ["normal", "changed", "recovery", "staging_failure"])
async def test_unlink_paired_archive(authenticated_client, sec_db, tmp_path, case, monkeypatch):
    from pullbox.services import issue_unlink
    from pullbox.utilities.executors.archive_metadata_staging import ArchiveMetadataStagingError

    client = authenticated_client
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        path.write_bytes(staged.path.read_bytes())
        async with sec_db.begin() as db:
            file = await db.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        original = path.read_bytes()
        result = await unlink(client, iid, external_id="42")
        assert result.status_code == 200, result.text
        assert result.json()["file_name"] == path.name
        assert path.read_bytes() == original
        current = original
        if case == "changed":
            with ZipFile(path, "a") as z:
                z.writestr("new.jpg", b"new")
            current = path.read_bytes()
        if case == "recovery":

            async def interrupt(*args):
                raise OSError("interrupted after publishing")

            monkeypatch.setattr(issue_unlink, "finalize_archive_publication", interrupt)
        if case == "staging_failure":

            def failed_stage(*args, **kwargs):
                raise ArchiveMetadataStagingError("worker unavailable")

            monkeypatch.setattr(issue_unlink, "stage_cbz_metadata_interruptible", failed_stage)
        applied = await unlink(client, iid, result.json()["review_key"], external_id="42")
        blocked = case in ("changed", "staging_failure")
        if blocked:
            assert applied.status_code == 409
            assert path.read_bytes() == current
        else:
            assert applied.status_code == 200, applied.text
            with ZipFile(path) as z:
                assert z.read("page.jpg") == b"page bytes"
                assert b">42</ID>" not in z.read("MetronInfo.xml")
                assert b"50-X" in z.read("ComicInfo.xml")
        async with sec_db() as db:
            assert bool(await db.scalar(select(IssueExternalIdentity))) == blocked
            assert await db.scalar(select(SeriesExternalIdentity))


@pytest.mark.parametrize(
    "case", ["wrong_number", "wrong_id", "malformed", "referenced", "hardlink", "unchanged"]
)
async def test_unsafe_files_never_grant_an_unlink(authenticated_client, sec_db, tmp_path, case):
    from pullbox.models.library import LibraryFileStorageMode

    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        with ZipFile(staged.path) as z:
            mi = z.read("MetronInfo.xml")
        if case == "wrong_id":
            mi = mi.replace(b">42</ID>", b">85</ID>")
        if case == "malformed":
            mi = b"<MetronInfo>"
        if case != "unchanged":
            with ZipFile(path, "a") as z:
                z.writestr(
                    "MetronInfo.xml", mi.replace(b"50-X", b"51-X") if case == "wrong_number" else mi
                )
        if case == "hardlink":
            (tmp_path / "other.cbz").hardlink_to(path)
        async with sec_db.begin() as db:
            file = await db.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            if case == "referenced":
                file.storage_mode = LibraryFileStorageMode.REFERENCED
        original = path.read_bytes()
        response = await unlink(authenticated_client, iid, external_id="42")
        if case == "unchanged":
            assert response.status_code == 200, response.text
            assert response.json()["documents"] == []
            done = await unlink(
                authenticated_client, iid, response.json()["review_key"], external_id="42"
            )
            assert done.status_code == 200, done.text
        else:
            assert response.status_code == 409, response.text
        assert path.read_bytes() == original
        async with sec_db() as db:
            assert bool(await db.scalar(select(IssueExternalIdentity))) == (case != "unchanged")
