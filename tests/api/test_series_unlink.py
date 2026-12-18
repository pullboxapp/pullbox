"""Series detachment is a scoped review, never a permanent ban."""

import json
from datetime import UTC, datetime
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.core.series_sidecar import render_series_sidecar
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_issue_metadata_links import issue_target as issue_target
from tests.api.test_issue_metadata_links import link
from tests.api.test_locg_links import post, search
from tests.api.test_locg_links import target as target
from tests.api.test_metadata_sources_api import csrf
from tests.api.test_series_metadata_links import confirmation, preview, url
from tests.api.test_series_metadata_links import link_target as link_target
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared

pytest_plugins = ["conftest_security"]


async def test_manual_relink_does_not_silently_restore_removed_crosswalks(
    authenticated_client, link_target, sec_db, monkeypatch
):
    from pullbox.core.metadata_identity import (
        ExternalIdentityRef,
        IdentityNamespace,
        MetadataEntityKind,
    )
    from pullbox.schemas.metadata_sources import MetadataFetch, MetadataPage, SourceStatus
    from pullbox.services.metadata_baselines import load_metadata_baseline
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from pullbox.services.metadata_series_refresh import refresh_series_catalog_from_sources
    from tests.unit.test_metadata_discovery import row
    from tests.unit.test_metadata_source_reads import issue_row

    async def profile(self, source, external_id):
        data = row(source, external_id)
        data.issue_count = 1
        data.cross_identities = [
            ExternalIdentityRef(IdentityNamespace.GCD, MetadataEntityKind.SERIES, "600")
        ]
        return MetadataFetch(status=SourceStatus.OK, data=data)

    async def catalog(self, source, external_id, *, page=1):
        return MetadataFetch(
            status=SourceStatus.OK, data=MetadataPage(results=[issue_row()], total=1)
        )

    client, sid = authenticated_client, link_target
    monkeypatch.setattr(MetadataSourceRegistry, "issues", catalog)
    monkeypatch.setattr(MetadataSourceRegistry, "series", profile)
    check = (await preview(client, sid)).json()
    assert len(check["additional_links"]) == 1
    result = await client.post(
        url(sid) + "/confirm", json=confirmation(check), headers=csrf(client)
    )
    assert result.status_code == 200, result.text
    review = (await detach(client, sid)).json()
    assert [ref["external_id"] for ref in review["removed"]] == ["42", "600"]
    result = await detach(client, sid, review["review_key"])
    assert result.status_code == 200, result.text
    check = (await preview(client, sid)).json()
    assert check["additional_links"] == []
    result = await client.post(
        url(sid) + "/confirm", json=confirmation(check), headers=csrf(client)
    )
    assert result.status_code == 200, result.text
    async with sec_db() as db:
        await refresh_series_catalog_from_sources(db, sid, link_metron_ids=True)
        baseline = await load_metadata_baseline(db, MetadataEntityKind.SERIES, sid)
        assert not any(r.external_id == "600" for r in baseline.snapshot.observed_identities)
        assert (await db.scalars(select(SeriesExternalIdentity.external_id))).all() == ["42"]


async def detach(client, sid, key=None, *, namespace="metron", external_id="42"):
    body = {"namespace": namespace, "external_id": external_id}
    if key:
        body["review_key"] = key
    path = url(sid) + "/unlink/" + ("confirm" if key else "preview")
    return await client.post(path, json=body, headers=csrf(client))


async def test_only_attributed_unlocked_series_data_and_scoped_caches_removed(
    authenticated_client, issue_target, sec_db
):
    from datetime import timedelta

    from pullbox.core.metadata_identity import MetadataEntityKind as Kind
    from pullbox.core.metadata_identity import MetadataSource
    from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
    from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, field_domain
    from pullbox.services.metadata_baselines import (
        MetadataBaselineWrite,
        load_metadata_baseline,
        save_metadata_baselines,
    )
    from pullbox.services.metadata_series_refresh_state import read_series_refresh_state

    now = datetime.now(UTC)
    async with sec_db.begin() as db:
        sid = (await db.get(Issue, issue_target)).series_id
        series = await db.get(Series, sid)
        series.description = "Provider description"
        series.language = "en"
        await db.flush()
        state = (await read_series_refresh_state(db, sid)).series
        snap = MetadataSnapshot(
            entity_kind=Kind.SERIES,
            identities=state.identities,
            values=state.values,
            origins=tuple(
                FieldOrigin(
                    field=key,
                    domain=field_domain(Kind.SERIES, key),
                    observed_at=now,
                    copied_from=MetadataSource.METRON_API,
                    provider_managed=key != "language",
                    user_override=key == "language",
                )
                for key in ("title", "description", "language")
            ),
        )
        await save_metadata_baselines(
            db, [MetadataBaselineWrite(sid, snap, state.baseline_revision)]
        )
        for operation, key in (
            ("series_details", "42"),
            ("issue_list", "42"),
            ("issue_details", "42"),
            ("series_details", "43"),
        ):
            db.add(
                Entry(
                    provider_name="metron_api",
                    cache_kind="source-read-v1",
                    cache_key=operation + key,
                    request={"operation": operation, "external_id": key},
                    payload={},
                    fetched_at=now,
                    expires_at=now + timedelta(hours=1),
                )
            )
    review = await detach(authenticated_client, sid)
    assert review.status_code == 200, review.text
    assert review.json()["cleared"] == ["description"]
    assert review.json()["preserved"] == ["language", "title"]
    result = await detach(authenticated_client, sid, review.json()["review_key"])
    assert result.status_code == 200, result.text
    async with sec_db() as db:
        saved = await db.get(Series, sid)
        assert (
            saved.language == "en"
            and saved.description is None
            and saved.title == "Existing series"
        )
        assert set(
            await db.scalars(select(Entry.cache_key).where(Entry.provider_name == "metron_api"))
        ) == {"issue_details42", "series_details43"}
        snapshot = (await load_metadata_baseline(db, Kind.SERIES, sid)).snapshot
        assert not snapshot.identities and "metron" not in snapshot.model_dump_json()


async def test_series_unlink_requires_operator_csrf_and_only_server_projection(
    authenticated_client, issue_target, sec_db
):
    async with sec_db() as db:
        sid = (await db.get(Issue, issue_target)).series_id
    path = url(sid) + "/unlink/confirm"
    data = {"external_id": "42", "namespace": "metron", "review_key": "f" * 64}
    assert (await authenticated_client.post(path, json=data)).status_code == 403
    malicious = await authenticated_client.post(
        path, json={**data, "issues": []}, headers=csrf(authenticated_client)
    )
    assert malicious.status_code == 422
    assert (await detach(authenticated_client, sid, "f" * 64)).status_code == 409
    async with sec_db() as db:
        assert await db.scalar(select(SeriesExternalIdentity))


async def test_comicvine_series_markers_without_a_comicvine_issue_match(
    authenticated_client, sec_db, tmp_path
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        folder = path.parent / "CV"
        folder.mkdir()
        comic = folder / path.name
        with ZipFile(staged.path) as original, ZipFile(comic, "w") as output:
            for name in original.namelist():
                data = original.read(name)
                if name == "ComicInfo.xml":
                    data = (
                        b"<ComicInfo><Number>50-X</Number>"
                        b"<Notes>My notes [cv_vol_id:200]</Notes></ComicInfo>"
                    )
                output.writestr(name, data)
        sidecar = folder / "series.json"
        sidecar.write_text('{"comicid":200,"metadata":{"CVID":"200","other":"retain"}}')
        async with sec_db.begin() as db:
            file = await db.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_path = str(comic)
            file.file_size = comic.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(comic.stat().st_mtime, UTC)
            (await db.get(Series, sid)).comicvine_id = 200
            db.add(
                SeriesExternalIdentity(
                    series_id=sid,
                    identity_namespace="comicvine",
                    external_id="200",
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
        args = dict(namespace="comicvine", external_id="200")
        check = await detach(authenticated_client, sid, **args)
        assert check.status_code == 200, check.text
        assert check.json()["issues"][0]["removed"] == []
        result = await detach(authenticated_client, sid, check.json()["review_key"], **args)
        assert result.status_code == 200, result.text
        assert json.loads(sidecar.read_bytes()) == {"metadata": {"other": "retain"}}
        with ZipFile(comic) as z:
            assert b"cv_vol_id" not in z.read("ComicInfo.xml")
            assert b"My notes" in z.read("ComicInfo.xml")
            assert b'id="12"' in z.read("MetronInfo.xml")
        async with sec_db() as db:
            assert (await db.get(Series, sid)).comicvine_id is None
            assert (await db.scalar(select(IssueExternalIdentity))).external_id == "42"


async def test_series_relink_requires_fresh_preview(authenticated_client, link_target, sec_db):
    client, sid = authenticated_client, link_target
    for _ in range(2):
        check = await preview(client, sid)
        assert check.status_code == 200, check.text
        result = await client.post(
            url(sid) + "/confirm", json=confirmation(check.json()), headers=csrf(client)
        )
        assert result.status_code == 200, result.text
        review = await detach(client, sid)
        assert review.status_code == 200, review.text
        key = review.json()["review_key"]
        result = await detach(client, sid, key)
        assert result.status_code == 200, result.text
        assert (await detach(client, sid, key)).status_code == 409
        async with sec_db() as db:
            assert not await db.scalar(select(SeriesExternalIdentity))
            assert (await db.get(Series, sid)).title == "Existing series"


async def test_locg_same_series_can_be_manually_relinked(target, authenticated_client, sec_db):
    _, path, _ = target
    sid = int(path.split("/")[-2])
    client = authenticated_client
    decision = await search(client, path)
    result = await post(client, path, action="confirm", **decision)
    assert result.status_code == 200, result.text
    review = await detach(client, sid, namespace="locg")
    assert review.status_code == 200, review.text
    assert (
        await detach(client, sid, review.json()["review_key"], namespace="locg")
    ).status_code == 200
    assert (await post(client, path, action="confirm", **decision)).status_code == 409
    fresh = await search(client, path)
    result = await post(client, path, action="confirm", **fresh)
    assert result.status_code == 200, result.text
    async with sec_db() as db:
        assert (await db.scalar(select(SeriesExternalIdentity))).external_id == "42"


async def test_series_previews_children_and_checks_staleness(
    authenticated_client, issue_target, sec_db
):
    client, iid = authenticated_client, issue_target
    await link(client, iid)
    async with sec_db.begin() as db:
        sid = (await db.get(Issue, iid)).series_id
        db.add(
            SeriesExternalIdentity(
                series_id=sid,
                identity_namespace="gcd",
                external_id="40",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        db.add(
            IssueExternalIdentity(
                issue_id=iid,
                identity_namespace="gcd",
                external_id="41",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
    review = await detach(client, sid)
    assert review.status_code == 200, review.text
    (row,) = review.json()["issues"]
    assert row["number"] == "50-X"
    assert [r["external_id"] for r in row["removed"]] == ["123"]
    async with sec_db.begin() as db:
        (await db.get(Issue, iid)).title = "Keep me"
    assert (await detach(client, sid, review.json()["review_key"])).status_code == 409
    fresh = await detach(client, sid)
    result = await detach(client, sid, fresh.json()["review_key"])
    assert result.status_code == 200, result.text
    async with sec_db() as db:
        assert (await db.scalars(select(SeriesExternalIdentity.external_id))).all() == ["40"]
        assert (await db.scalars(select(IssueExternalIdentity.external_id))).all() == ["41"]
        assert (await db.get(Issue, iid)).title == "Keep me"


@pytest.mark.parametrize(
    "change",
    ["none", "file", "json", "symlink", "foreign", "interrupted", "tampered", "library_only"],
)
async def test_series_preflights_json_and_comic_before_writes(
    authenticated_client, sec_db, tmp_path, change, monkeypatch
):
    client = authenticated_client
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        folder = path.parent / "Example"
        folder.mkdir()
        comic = folder / path.name
        comic.write_bytes(
            path.read_bytes() if change == "library_only" else staged.path.read_bytes()
        )
        async with sec_db.begin() as db:
            file = await db.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_path = str(comic)
            file.file_size = comic.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(comic.stat().st_mtime, UTC)
        sidecar = folder / "series.json"
        sidecar.write_bytes(
            render_series_sidecar(
                plan.series, (), b'{"custom":"keep"}', updated_at=datetime.now(UTC)
            )
        )
        original = sidecar.read_bytes(), comic.read_bytes()
        if change == "symlink":
            sidecar.rename(folder / "old")
            sidecar.symlink_to(folder / "old")
        if change == "foreign":
            sidecar.write_text('{"comicid":12345}')
        review = await detach(client, sid, external_id="12")
        if change in {"symlink", "foreign"}:
            assert review.status_code == 409
            assert comic.read_bytes() == original[1]
            return
        assert review.status_code == 200, review.text
        assert review.json()["sidecars"] == [str(sidecar)]
        assert review.json()["issues"][0]["file_name"] == comic.name
        assert original == (sidecar.read_bytes(), comic.read_bytes())
        if change == "json":
            sidecar.write_text('{"custom":"new"}')
        if change == "file":
            with ZipFile(comic, "a") as z:
                z.writestr("new.jpg", b"changed")
        current = sidecar.read_bytes(), comic.read_bytes()
        if change in {"interrupted", "tampered", "library_only"}:

            def fail(*args):
                raise OSError("no space")

            with monkeypatch.context() as patch:
                patch.setattr("pullbox.services.series_unlink._publish_folders", fail)
                failed = await detach(client, sid, review.json()["review_key"], external_id="12")
            assert failed.status_code == 409
            assert sidecar.read_bytes() == original[0]
            async with sec_db() as db:
                assert await db.scalar(select(SeriesExternalIdentity))
                if change == "library_only":
                    assert await db.scalar(select(IssueExternalIdentity))
                else:
                    assert not await db.scalar(select(IssueExternalIdentity))
            finished = comic.stat().st_ino, comic.read_bytes()
            if change == "tampered":
                with ZipFile(comic, "a") as z:
                    z.writestr("extra.jpg", b"edited")
                assert (await detach(client, sid, external_id="12")).status_code == 409
                return
            review = await detach(client, sid, external_id="12")
            assert review.status_code == 200, review.text
            if change != "library_only":
                assert not review.json()["issues"]
        result = await detach(client, sid, review.json()["review_key"], external_id="12")
        if change == "library_only":
            assert result.status_code == 200, result.text
            assert finished == (comic.stat().st_ino, comic.read_bytes())
            async with sec_db() as db:
                assert not await db.scalar(select(IssueExternalIdentity))
            return
        if change == "interrupted":
            assert finished == (comic.stat().st_ino, comic.read_bytes())
        elif change != "none":
            assert result.status_code == 409
            assert current == (sidecar.read_bytes(), comic.read_bytes())
            async with sec_db() as db:
                assert await db.scalar(select(SeriesExternalIdentity))
                assert await db.scalar(select(IssueExternalIdentity))
            return
        assert result.status_code == 200, result.text
        data = json.loads(sidecar.read_bytes())
        assert data["custom"] == "keep" and data["pullbox"]["snapshot"]["identities"] == []
        assert "metron" not in data["pullbox"]["links"]
        with ZipFile(comic) as z:
            assert z.read("page.jpg") == b"page bytes"
            assert b'id="12"' not in z.read("MetronInfo.xml")
            assert b">42</ID>" not in z.read("MetronInfo.xml")
        async with sec_db() as db:
            assert not await db.scalar(select(SeriesExternalIdentity))
            assert not await db.scalar(select(IssueExternalIdentity))
