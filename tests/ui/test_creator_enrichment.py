"""Creator discovery never changes selected billing or widens approved provider access."""

from datetime import UTC, datetime, timedelta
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
sec_db = test_enrichment_jobs.sec_db
manager = test_enrichment_jobs.manager
CREDITS = URL + "/creator-credits"
PROFILES = URL + "/creators"


@pytest.mark.parametrize("case", ["ok", "queued", "during", "timeout", "wrong", "same"])
async def test_refresh_saved_creators_only(
    authenticated_client, sec_db, manager, monkeypatch, tmp_path, case
):
    from pullbox.services import cover_resolver
    from pullbox.services.character_lifecycle import creator_stem

    sid = await people(sec_db)
    stamp = datetime.now(UTC) - timedelta(days=2)
    old = "https://static.metron.cloud/media/creator/old.jpg"
    async with sec_db.begin() as db:
        await db.execute(
            update(CreatorProfile)
            .where(CreatorProfile.external_id == "45")
            .values(checked_at=stamp, biography="Before", image_url=old)
        )
    monkeypatch.setattr(cover_resolver, "resolve_covers_dir", AsyncMock(return_value=tmp_path))
    portrait = tmp_path / "creators" / (creator_stem("metron", "45") + ".jpg")
    thumb = portrait.parent / "thumbnails" / portrait.name
    thumb.parent.mkdir(parents=True)
    portrait.write_bytes(b"saved")
    thumb.write_bytes(b"small")

    async def newer():
        async with sec_db.begin() as db:
            await db.execute(
                update(CreatorProfile)
                .where(CreatorProfile.external_id == "45")
                .values(checked_at=datetime.now(UTC), biography="Newer")
            )

    async def read(key):
        if case == "during":
            await newer()
        if case == "timeout":
            raise MetadataSourceError(SourceStatus.TIMEOUT)
        return MetadataFetch[CreatorDetails](
            status=SourceStatus.OK,
            data=CreatorDetails(
                external_id="987" if case == "wrong" else key,
                name="Writer",
                biography="After",
                image_url=old
                if case == "same"
                else "https://static.metron.cloud/media/creator/new.jpg",
            ),
        )

    fetch = AsyncMock(side_effect=read)
    monkeypatch.setattr(MetronSource, "creator", fetch)
    client = authenticated_client
    path = PROFILES + f"?series_id={sid}&source=metron_api"
    _, missing = await proof(client, path)
    assert "Refresh saved" in missing and "Fetch 1 profile" in missing
    token, body = await proof(client, path + "&mode=refresh")
    assert "Refresh 1 profile" in body and "Estimated online lookups: 1" in body
    assert "Metron #45" in body and "Metron #46" not in body
    fetch.assert_not_awaited()
    job = await post(client, PROFILES, preview_token=token)
    if case == "queued":
        await newer()
    await manager.dispatch_next()
    result = (await client.get(job)).text
    assert "source=metron_api&amp;mode=refresh" in result
    if case == "queued":
        fetch.assert_not_awaited()
    else:
        fetch.assert_awaited_once_with("45")
    async with sec_db() as db:
        saved, untouched = (
            await db.scalars(select(CreatorProfile).order_by(CreatorProfile.external_id))
        ).all()
        assert not untouched.checked_at
        if case in ("ok", "same"):
            assert "Refreshed 1 creator profile" in result
            assert saved.biography == "After" and saved.checked_at > stamp
        else:
            assert saved.biography == ("Newer" if case in ("during", "queued") else "Before")
            assert saved.image_url == old
        assert portrait.exists() == thumb.exists() == (case != "ok")


async def test_uncovered_only_rechecks_saved_billing(
    authenticated_client, sec_db, manager, monkeypatch
):
    from pullbox.models import Creator

    sid, iid = await seed_credit(sec_db)
    forbid_online(monkeypatch)
    path = CREDITS + f"?series_id={sid}&coverage=missing"
    client = authenticated_client
    assert "Issue links to check: 0" in (await client.get(path)).text
    async with sec_db.begin() as db:
        author = Creator(name="Writer")
        db.add(author)
        await db.flush()
        db.add(IssueCreator(issue_id=iid, creator_id=author.id, role="Writer"))
    token, page = await proof(client, path)
    assert "Issue links to check: 1" in page
    job = await post(client, CREDITS, preview_token=token)
    async with sec_db.begin() as db:
        await db.execute(delete(IssueCreator))
    await manager.dispatch_next()
    assert "coverage=missing" in (await client.get(job)).text
    async with sec_db() as db:
        assert not await db.scalar(select(CreatorCredit.id))
    assert "Issue links to check: 1" in (await client.get(CREDITS + "?scope=library")).text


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


@pytest.mark.parametrize("source", [MetadataSource.COMICVINE_API, MetadataSource.METRON_API])
@pytest.mark.parametrize("has_credits", [True, False])
async def test_discovery_upgrades_legacy_credits_once_after_online_approval(
    authenticated_client, sec_db, manager, monkeypatch, source, has_credits
):
    from pullbox.models import Creator
    from pullbox.providers.metadata.sources import ComicVineApiSource
    from pullbox.schemas.metadata_sources import ProviderIssueRead

    sid, iid = await seed_cached_details(sec_db, source)
    async with sec_db.begin() as db:
        cached = await db.scalar(
            select(Entry).where(Entry.request["operation"].as_string() == "issue_details")
        )
        old = dict(cached.payload["data"])
        old.pop("creator_credits", None)
        cached.payload = {**cached.payload, "data": old, "validator": "old-issue"}
        if source == MetadataSource.METRON_API:
            await db.execute(
                update(MetadataSourceConfig).values(
                    credential_secret=encrypt_secret("fixture-only")
                )
            )
        author = Creator(name="Writer")
        db.add(author)
        await db.flush()
        db.add(IssueCreator(issue_id=iid, creator_id=author.id, role="Writer"))
    monkeypatch.setattr(
        "pullbox.services.metadata_sources.get_comicvine_api_key",
        AsyncMock(return_value="fixture-only"),
    )
    credits = billing("45", "Writer", "Writer") if has_credits else ()
    fresh = ProviderIssueRead(**old, creator_credits=credits)
    fetch = AsyncMock(return_value=MetadataFetch(status=SourceStatus.OK, data=fresh))
    adapter = MetronSource if source == MetadataSource.METRON_API else ComicVineApiSource
    monkeypatch.setattr(adapter, "issue", fetch)
    client = authenticated_client
    scope = CREDITS + f"?series_id={sid}&coverage=missing"
    assert "Issue links to check: 0" in (await client.get(scope)).text
    path = scope + f"&source={source.value}"
    token, body = await proof(client, path)
    assert "Estimated online lookups: 1" in body
    fetch.assert_not_awaited()
    await post(client, CREDITS, preview_token=token)
    await manager.dispatch_next()
    fetch.assert_awaited_once_with("101", validator=None)
    async with sec_db() as db:
        roles = list(await db.scalars(select(CreatorCredit.role)))
        assert roles == (["writer"] if has_credits else [])
        cached = await db.scalar(
            select(Entry).where(Entry.request["operation"].as_string() == "issue_details")
        )
        assert len(cached.payload["data"]["creator_credits"]) == int(has_credits)
    assert "Issue links to check: 0" in (await client.get(path)).text
    assert fetch.await_count == 1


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


async def test_locg_discovery_keeps_the_content_behind_saved_billing(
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
        assert list(
            await db.scalars(
                select(IssueContent.content_kind).order_by(IssueContent.sequence_number)
            )
        ) == ["story", "preview"]
        assert not await db.scalar(select(IssueCreator.creator_id))


async def test_locg_creator_approval_is_bound_to_story_evidence(sec_db, monkeypatch):
    from pullbox.services import character_discovery as discovery
    from tests.unit.test_locg_contents import detail, story

    data = detail('<section id="stories">' + story(1, "Story", "Main") + "</section>")
    sid, _ = await locg_case(sec_db, monkeypatch, data)
    forbid_online(monkeypatch)
    async with sec_db() as db:
        plan = await discovery.preview(db, sid, 1, creators=True)
        (target,) = plan.targets
        changed = data.model_copy(
            update={"contents": (data.contents[0].model_copy(update={"title": "Other"}),)}
        )
        monkeypatch.setattr(discovery, "_locg", AsyncMock(return_value={target["id"]: changed}))
        assert await discovery.discover(db, target, creators=True) == (SourceStatus.NOT_QUERIED, 0)
        assert not await db.scalar(select(IssueContent.id))
        assert not await db.scalar(select(CreatorCredit.id))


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


async def local_catalog(sec_db, tmp_path, case="credits"):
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
        CREATE TABLE gcd_issue_credit(id INTEGER PRIMARY KEY, issue_id INTEGER,creator_id INTEGER,
            credit_type_id INTEGER,credit_name TEXT,credited_as TEXT,
            uncertain INTEGER,deleted INTEGER);
        """)
        if case != "credits":
            db.execute("DELETE FROM gcd_story_credit")
        if case == "invalid":
            db.execute("INSERT INTO gcd_issue_credit VALUES (1,9000,999,1,NULL,NULL,0,0)")
        if case == "uncertain":
            db.execute(
                "INSERT INTO gcd_story_credit(id,story_id,creator_id,credit_type_id,uncertain) "
                "VALUES (1,101,10,1,1)"
            )
        if case == "partial":
            db.execute("DROP TABLE gcd_issue_credit")
    snapshot = await validate_candidate(str(path))
    async with sec_db.begin() as db:
        await db.execute(
            update(SeriesExternalIdentity).values(identity_namespace="gcd", external_id="2999")
        )
        await db.execute(
            update(Link).values(
                identity_namespace="gcd", external_id="99999" if case == "absent" else "9000"
            )
        )
        db.add(
            MetadataSourceConfig(
                source="gcd_local", enabled=True, priority=1, settings={"database_path": str(path)}
            )
        )
        await activate_snapshot(db, snapshot)


@pytest.mark.parametrize("case", ["empty", "absent", "invalid", "uncertain", "partial"])
async def test_creator_check_requires_proof_and_is_separate(sec_db, tmp_path, monkeypatch, case):
    from pullbox.services import character_discovery as discovery

    await local_catalog(sec_db, tmp_path, case)
    forbid_online(monkeypatch)
    async with sec_db() as db:
        plan = await discovery.preview(db, None, 1, source="gcd_local", creators=True)
        (target,) = plan.targets
        status, _ = await discovery.discover(db, target, creators=True)
        again = await discovery.preview(db, None, 1, source="gcd_local", creators=True)
        chars = await discovery.preview(db, None, 1, source="gcd_local")
        assert chars.missing == 1
        if case not in ("empty", "absent"):
            assert again.missing == 1 and not again.checked_empty
            return
        assert status == (SourceStatus.NOT_FOUND if case == "absent" else SourceStatus.EMPTY)
        assert not again.missing and not again.token
        assert again.checked_empty == int(case == "empty")
        assert again.not_in_catalog == int(case == "absent")
        assert await discovery.discover(db, target, creators=True) == (SourceStatus.NOT_QUERIED, 0)
        await db.execute(update(Link).values(revision=12))
        assert (
            await discovery.preview(db, None, 1, source="gcd_local", creators=True)
        ).missing == 1


async def test_local_catalog_creator_workflow(
    authenticated_client, sec_db, manager, tmp_path, monkeypatch
):
    await local_catalog(sec_db, tmp_path)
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
        from pullbox.models import ContentCredit

        assert set(await db.scalars(select(IssueContent.external_id))) == {"101", "102", "103"}
        assert set(
            await db.scalars(
                select(ContentCredit.creator_external_id).where(
                    ContentCredit.creator_external_id.is_not(None)
                )
            )
        ) == {"73", "74"}
        assert not await db.scalar(select(IssueCreator.creator_id))
    uri = PROFILES + "?scope=library&source=gcd_local&mode=refresh"
    token, body = await proof(authenticated_client, uri)
    assert "Estimated online lookups: 0" in body and "Refresh 2 profiles" in body
    job = await post(authenticated_client, PROFILES, preview_token=token)
    await manager.dispatch_next()
    assert "Refreshed 2 creator profiles" in (await authenticated_client.get(job)).text


async def test_job_poll_cannot_read_or_rollback_pending_creator_credits(
    authenticated_client, sec_db, manager, monkeypatch
):
    from pullbox.services import creator_registry
    from pullbox.utilities.models import JobState, UtilityJob

    sid, _ = await seed_credit(sec_db, MetadataSource.COMICVINE_API)
    forbid_online(monkeypatch)
    token, _ = await proof(authenticated_client, CREDITS + f"?series_id={sid}")
    await post(authenticated_client, CREDITS, preview_token=token)
    observations = []

    async def index_with_poll(db, *args, **kwargs):
        await index_credits(db, *args, **kwargs)
        # Close the cancellation reader while discovery still owns its savepoint.
        pending = await db.scalar(select(CreatorProfile.external_id))
        async with sec_db() as reader:
            state = await reader.scalar(select(UtilityJob.state))
            visible = await reader.scalar(select(CreatorProfile.external_id))
            observations.append((pending, state, visible))

    monkeypatch.setattr(creator_registry, "index_credits", index_with_poll)
    await manager.dispatch_next()
    assert observations == [("45", JobState.RUNNING, None)]
    async with sec_db() as db:
        assert await db.scalar(select(UtilityJob.state)) == JobState.COMPLETED
        assert await db.scalar(select(CreatorProfile.external_id)) == "45"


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
