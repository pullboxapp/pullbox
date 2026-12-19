"""Creator discovery never changes selected billing or widens approved provider access."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select, update

from pullbox.core.encryption import encrypt_secret
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import CreatorCredit, CreatorProfile, Issue, IssueContent, IssueCreator
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.providers.metadata.locg import IssueDetails
from pullbox.providers.metadata.metron import MetronSource
from pullbox.schemas.creator import CreatorDetails, billing
from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
from pullbox.services.creator_registry import index_credits
from pullbox.services.metadata_discovery import MetadataSourceError
from tests.ui import test_enrichment_jobs
from tests.ui.test_character_checks import locg_case
from tests.ui.test_character_enrichment import proof
from tests.ui.test_enrichment_jobs import forbid_online, headers, post, seed_cached_details
from tests.ui.test_utilities_enrichment import URL

pytest_plugins = ["conftest_security"]
manager = test_enrichment_jobs.manager
CREDITS = URL + "/creator-credits"
PROFILES = URL + "/creators"


async def seed_credit(factory, source=MetadataSource.METRON_API):
    sid, iid = await seed_cached_details(factory, source)
    async with factory.begin() as db:
        cached = await db.scalar(
            select(Entry).where(Entry.request["operation"].as_string() == "issue_details")
        )
        cached.payload = {
            **cached.payload,
            "data": {
                **cached.payload["data"],
                "creator_credits": [
                    item.model_dump(mode="json")
                    for item in billing("45", "Writer", "Writer, Cover")
                ],
            },
        }
    return sid, iid


@pytest.mark.parametrize("source", [MetadataSource.COMICVINE_API, MetadataSource.METRON_API])
async def test_confirmed_creator_credits_use_cached_ids_only(
    authenticated_client, sec_db, manager, monkeypatch, source
):
    client = authenticated_client
    sid, iid = await seed_credit(sec_db, source)
    forbid_online(monkeypatch)
    root = (await client.get(URL)).text
    assert "Creator credits" in root and "Creator profiles" in root
    token, body = await proof(client, CREDITS + f"?series_id={sid}")
    assert "Estimated online lookups: 0" in body
    assert "Discover creator credits" in body
    assert (
        await client.post(
            URL + "/appearances", data={"preview_token": token}, headers=headers(client)
        )
    ).status_code == 409
    path = await post(client, CREDITS, preview_token=token)
    assert path == await post(client, CREDITS, preview_token=token)
    await manager.dispatch_next()
    result = (await client.get(path)).text
    assert "2 creator credits added" in result and "/creators?series_id=" in result
    assert 'name="preview_token"' not in (await client.get(CREDITS + "?scope=library")).text
    async with sec_db() as db:
        assert sorted(await db.scalars(select(CreatorCredit.role))) == ["cover", "writer"]
        assert not await db.scalar(select(IssueCreator.creator_id))
        assert (await db.get(Issue, iid)).title == "Already set"
        person = await db.scalar(select(CreatorProfile))
        assert person.external_id == "45" and not person.checked_at


@pytest.mark.parametrize("change", ["cache", "link", "settings"])
async def test_creator_job_skips_drift(authenticated_client, sec_db, manager, monkeypatch, change):
    await seed_credit(sec_db)
    forbid_online(monkeypatch)
    token, _ = await proof(authenticated_client, CREDITS + "?scope=library")
    await post(authenticated_client, CREDITS, preview_token=token)
    async with sec_db.begin() as db:
        if change == "cache":
            await db.execute(delete(Entry))
        elif change == "link":
            await db.execute(update(Link).values(revision=17))
        else:
            await db.execute(update(MetadataSourceConfig).values(revision=17))
    await manager.dispatch_next()
    async with sec_db() as db:
        assert not await db.scalar(select(CreatorCredit.id))


async def test_locg_uses_bound_saved_billing_no_issue_or_story_edits(
    authenticated_client, sec_db, manager, monkeypatch
):
    from tests.unit.test_locg_contents import detail, story

    facts = detail(
        '<section id="stories">'
        + story(1, "Story", "Main")
        + story(2, "Story Excerpt", "Next")
        + "</section>"
    )
    data = IssueDetails(
        contents=facts.contents,
        creator_credits=billing("71", "Someone", "Designer", scope="production"),
    )
    await locg_case(sec_db, monkeypatch, data)
    forbid_online(monkeypatch)
    path = CREDITS + "?scope=library"
    assert (await authenticated_client.get(path + "&source=locg")).status_code == 422
    token, body = await proof(authenticated_client, path)
    assert "Estimated online lookups: 0" in body
    await post(authenticated_client, CREDITS, preview_token=token)
    await manager.dispatch_next()
    async with sec_db() as db:
        assert sorted(await db.scalars(select(CreatorCredit.scope))) == [
            "preview",
            "production",
            "story",
        ]
        assert not await db.scalar(select(IssueContent.id))


async def people(factory):
    sid, iid = await seed_credit(factory)
    async with factory.begin() as db:
        await db.execute(
            update(MetadataSourceConfig).values(credential_secret=encrypt_secret("fixture-token"))
        )
        await index_credits(
            db, iid, "metron_api", "101", "42", billing("45", "Writer", "Writer, Cover")
        )
        issue = Issue(series_id=sid, issue_number=2)
        db.add(issue)
        await db.flush()
        db.add(
            Link(
                issue_id=issue.id,
                identity_namespace="metron",
                external_id="102",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        await db.flush()
        await index_credits(
            db,
            issue.id,
            "metron_api",
            "102",
            "42",
            billing("45", "Writer", "Writer") + billing("46", "Artist", "Artist"),
        )
    return sid


@pytest.mark.parametrize("case", ["ok", "hold", "stale", "wrong_id"])
async def test_creator_profiles_queued_once_and_bound_to_selection(
    authenticated_client, sec_db, manager, monkeypatch, case
):
    sid = await people(sec_db)

    async def load(key):
        if case == "hold":
            raise MetadataSourceError(SourceStatus.AUTHENTICATION_FAILED)
        return MetadataFetch[CreatorDetails](
            status=SourceStatus.OK,
            data=CreatorDetails(
                external_id="101" if case == "wrong_id" else key,
                name="Full name",
                aliases=["Alias"],
                biography="Bio",
                cv_id="42496",
                image_url="https://static.metron.cloud/media/creator/test.jpg",
            ),
        )

    fetch = AsyncMock(side_effect=load)
    monkeypatch.setattr(MetronSource, "creator", fetch)
    client = authenticated_client
    path = PROFILES + f"?series_id={sid}&source=metron_api"
    token, body = await proof(client, path)
    assert "Estimated online lookups: 2" in body and "Fetch 2 profiles" in body
    fetch.assert_not_awaited()
    assert (
        await client.post(
            URL + "/characters", data={"preview_token": token}, headers=headers(client)
        )
    ).status_code == 409
    job = await post(client, PROFILES, preview_token=token)
    if case == "stale":
        async with sec_db.begin() as db:
            await db.execute(delete(Link))
    await manager.dispatch_next()
    reply = (await client.get(job)).text
    assert "Creator profiles" in reply
    async with sec_db() as db:
        if case == "ok":
            assert "Saved 2 creator profiles" in reply
            assert sorted(c.args[0] for c in fetch.await_args_list) == ["45", "46"]
            assert 'name="preview_token"' not in (await client.get(path)).text
            assert set(await db.scalars(select(CreatorProfile.biography))) == {"Bio"}
            assert set(await db.scalars(select(CreatorProfile.metron_cv_id))) == {"42496"}
        else:
            assert not await db.scalar(select(CreatorProfile.checked_at))
            if case == "hold":
                fetch.assert_awaited_once()
                assert "credentials" in reply
            if case == "stale":
                fetch.assert_not_awaited()


@pytest.mark.parametrize("drift", [False, True])
async def test_confirm_metron_credits_only_after_preview(
    authenticated_client, sec_db, manager, monkeypatch, drift
):
    from tests.ui.test_character_discovery import roster

    sid, _ = await seed_credit(sec_db)
    async with sec_db.begin() as db:
        await db.execute(delete(Entry))
        await db.execute(
            update(MetadataSourceConfig).values(credential_secret=encrypt_secret("fixture-only"))
        )

    async def read(key, *, validator=None):
        if drift:
            async with sec_db.begin() as db:
                await db.execute(update(Link).values(revision=12))
        issue = roster(key).model_copy(
            update={"creator_credits": billing("45", "Creator", "Writer")}
        )
        return MetadataFetch(status=SourceStatus.OK, data=issue)

    fetch = AsyncMock(side_effect=read)
    monkeypatch.setattr(MetronSource, "issue", fetch)
    path = CREDITS + f"?series_id={sid}"
    assert 'name="preview_token"' not in (await authenticated_client.get(path)).text
    token, body = await proof(authenticated_client, path + "&source=metron_api")
    assert "Estimated online lookups: 1" in body
    fetch.assert_not_awaited()
    await post(authenticated_client, CREDITS, preview_token=token)
    await manager.dispatch_next()
    assert fetch.await_count == 1
    async with sec_db() as db:
        assert (await db.scalar(select(CreatorCredit.role))) == (None if drift else "writer")


async def test_local_catalog_creator_workflow(
    authenticated_client, sec_db, manager, tmp_path, monkeypatch
):
    import sqlite3
    from contextlib import closing

    from pullbox.models.metadata_identity import SeriesExternalIdentity
    from pullbox.providers.metadata.gcd_local_database import validate_candidate
    from pullbox.services.gcd_local_activation import activate_snapshot
    from tests.integration.metadata_identity.test_content_attribution import rich_dump
    from tests.ui.test_utilities_enrichment import seed

    await seed(sec_db)
    path = rich_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
        CREATE TABLE gcd_creator(id INTEGER PRIMARY KEY,gcd_official_name TEXT,
                                 deleted INTEGER,bio TEXT);
        INSERT INTO gcd_creator VALUES (73,'Sam One',0,'First bio'),(74,'Sam Two',0,'Second bio');
        """)
    snapshot = await validate_candidate(str(path))
    async with sec_db.begin() as db:
        await db.execute(
            update(SeriesExternalIdentity).values(identity_namespace="gcd", external_id="2999")
        )
        await db.execute(update(Link).values(identity_namespace="gcd", external_id="9000"))
        db.add(
            MetadataSourceConfig(
                source="gcd_local", enabled=True, priority=1, settings={"database_path": str(path)}
            )
        )
        await activate_snapshot(db, snapshot)
    forbid_online(monkeypatch)
    for route, count in [
        (CREDITS, "2 creator credits added"),
        (PROFILES, "Saved 2 creator profiles"),
    ]:
        uri = route + "?scope=library&source=gcd_local"
        token, body = await proof(authenticated_client, uri)
        assert "Estimated online lookups: 0" in body
        job = await post(authenticated_client, route, preview_token=token)
        await manager.dispatch_next()
        assert count in (await authenticated_client.get(job)).text
        assert 'name="preview_token"' not in (await authenticated_client.get(uri)).text
    async with sec_db() as db:
        assert set(await db.scalars(select(CreatorProfile.biography))) == {
            "First bio",
            "Second bio",
        }
        assert not await db.scalar(select(IssueContent.id))


@pytest.mark.parametrize("case", ["saved", "changed", "cache"])
async def test_saved_billing_is_a_fallback_not_a_second_source(
    authenticated_client, sec_db, manager, monkeypatch, case
):
    from pullbox.models import Creator, Series

    sid, iid = await seed_credit(sec_db, MetadataSource.COMICVINE_API)
    async with sec_db.begin() as db:
        (await db.get(Issue, iid)).comicvine_id = 101
        (await db.get(Series, sid)).comicvine_id = 42
        author = Creator(name="Legacy writer", comicvine_id=77)
        db.add(author)
        await db.flush()
        db.add(IssueCreator(issue_id=iid, creator_id=author.id, role="Writer"))
        if case != "cache":
            await db.execute(delete(Entry))
    forbid_online(monkeypatch)
    path = CREDITS + f"?series_id={sid}"
    token, _ = await proof(authenticated_client, path)
    await post(authenticated_client, CREDITS, preview_token=token)
    if case == "changed":
        async with sec_db.begin() as db:
            (await db.get(Series, sid)).comicvine_id = 43
    await manager.dispatch_next()
    async with sec_db() as db:
        assert (
            list(await db.scalars(select(CreatorProfile.external_id)))
            == {"cache": ["45"], "changed": [], "saved": ["77"]}[case]
        )
        assert (await db.scalar(select(IssueCreator.role))) == "Writer"
    assert 'name="preview_token"' not in (await authenticated_client.get(path)).text
