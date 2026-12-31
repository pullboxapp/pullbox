"""Operator-confirmed character runs never fetch issues, files or portraits."""

import re
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select, update

from pullbox.core.encryption import encrypt_secret
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import CharacterOccurrence, Issue, LibraryCharacter, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.providers.metadata.metron import MetronSource
from pullbox.providers.metadata.metron_normalization import character
from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
from pullbox.services.character_links import identity_links
from pullbox.services.metadata_discovery import MetadataSourceError
from pullbox.utilities.models import JobState, UtilityJob
from tests.ui import test_enrichment_jobs
from tests.ui.test_enrichment_jobs import headers, post
from tests.ui.test_utilities_enrichment import LINK, URL

pytest_plugins = ["conftest_security"]
sec_db = test_enrichment_jobs.sec_db
manager = test_enrichment_jobs.manager
PROFILES = URL + "/characters"


async def populate(db):
    metron = MetadataSource.METRON_API
    db.add(
        MetadataSourceConfig(
            source=metron.value,
            enabled=True,
            priority=1,
            revision=3,
            credential_secret=encrypt_secret("fixture-token"),
        )
    )
    heroes = {
        key: LibraryCharacter(name=name, source=metron.value, external_id=key, universe_id="")
        for key, name in [("60", "Lee"), ("61", "Dawn"), ("62", "Already checked"), ("63", "Other")]
    }
    heroes["62"].checked_at = datetime.now(UTC)
    cv = LibraryCharacter(
        name="Other spelling", source="comicvine_api", external_id="67", universe_id=""
    )
    db.add_all([*heroes.values(), cv])
    series = [Series(title=name, sort_title=name) for name in ("Heroes", "Other title")]
    db.add_all(series)
    await db.flush()
    for n, row in enumerate(series):
        attrs = {**LINK, "identity_namespace": metron.identity_namespace}
        parent = SeriesExternalIdentity(series_id=row.id, external_id=str(42 + n), **attrs)
        db.add(parent)
        for number, keys in enumerate([["60", "61"], ["60", "62"]] if not n else [["60", "63"]], 1):
            issue = Issue(series_id=row.id, issue_number=number, title="Keep me")
            db.add(issue)
            await db.flush()
            link = IssueExternalIdentity(
                issue_id=issue.id, external_id=str(100 + 10 * n + number), **attrs
            )
            db.add(link)
            await db.flush()
            for key in keys:
                db.add(
                    CharacterOccurrence(
                        parent_id=parent.id,
                        identity_id=link.id,
                        character_id=heroes[key].id,
                        occurrence_key=key,
                    )
                )
            if not n and number == 1:
                comic = SeriesExternalIdentity(series_id=row.id, external_id="88", **LINK)
                comic_issue = IssueExternalIdentity(issue_id=issue.id, external_id="99", **LINK)
                db.add_all([comic, comic_issue])
                await db.flush()
                db.add(
                    CharacterOccurrence(
                        parent_id=comic.id,
                        identity_id=comic_issue.id,
                        character_id=cv.id,
                        occurrence_key="67",
                    )
                )
    return series[0].id, heroes["60"].id


def answer(key):
    return MetadataFetch(
        status=SourceStatus.OK,
        data=character(
            {
                "id": int(key),
                "name": f"Hero {key}",
                "desc": "New profile",
                "alias": ["Alias"],
                "image": "https://static.metron.cloud/media/character/2025/01/02/person.jpg",
                **({"cv_id": 67} if key == "60" else {}),
            }
        ),
    )


@pytest.fixture
async def profiles(sec_db, monkeypatch):
    async with sec_db.begin() as db:
        sid, cid = await populate(db)
    load = AsyncMock(side_effect=answer)
    monkeypatch.setattr(MetronSource, "character", load)
    return sid, cid, load


async def proof(client, path):
    response = await client.get(path)
    assert response.status_code == 200
    token = re.search(r'name="preview_token" value="([^"]+)"', response.text)
    assert token
    return token[1], " ".join(re.sub(r"<[^>]*>", " ", response.text).split())


@pytest.mark.parametrize("library", [False, True])
async def test_profile_run_is_scoped_unique_explicit_and_cached(
    authenticated_client, sec_db, profiles, manager, library
):
    sid, cid, load = profiles
    client = authenticated_client
    assert "Character profiles" in (await client.get(URL)).text
    assert "Heroes" in (await client.get(PROFILES + "?q=hero")).text
    path = PROFILES + ("?scope=library" if library else f"?series_id={sid}")
    token, message = await proof(client, path)
    assert ("Estimated Metron lookups: 3" if library else "Estimated Metron lookups: 2") in message
    assert "Already cached: 1" in message
    assert "Dawn" in message and "Lee" in message
    load.assert_not_awaited()
    job = await post(client, PROFILES, preview_token=token)
    assert await post(client, PROFILES, preview_token=token) == job
    assert "Character profiles" in (await client.get(job)).text
    await manager.dispatch_next()
    assert sorted(c.args[0] for c in load.await_args_list) == (
        ["60", "61", "63"] if library else ["60", "61"]
    )
    saved = (await client.get(job)).text
    assert "Profile saved" in saved and "Preview again" in saved
    assert f'/issues/{cid}"' not in saved
    assert job in (await client.get(URL)).text
    again = await client.get(path)
    assert "All profiles are cached" in again.text and 'name="preview_token"' not in again.text
    async with sec_db() as db:
        assert (await db.get(LibraryCharacter, cid)).description == "New profile"
        assert (await identity_links(db, cid))[0].target.external_id == "67"
        assert set(await db.scalars(select(Issue.title))) == {"Keep me"}
        assert "fixture-token" not in (await db.scalar(select(UtilityJob.config)))


async def test_profile_confirmation_includes_other_preview_pages(
    authenticated_client, profiles, manager, monkeypatch
):
    monkeypatch.setattr("pullbox.services.character_enrichment.PAGE_SIZE", 1)
    sid, _, load = profiles
    path = PROFILES + f"?series_id={sid}"
    _, first = await proof(authenticated_client, path)
    token, second = await proof(authenticated_client, path + "&page=2")
    assert "Dawn" in first and "Lee" not in first
    assert "Dawn" not in second and "Lee" in second
    assert "Includes all 2 pages" in second and "Fetch 2 profiles" in second
    load.assert_not_awaited()
    job = await post(authenticated_client, PROFILES, preview_token=token)
    await manager.dispatch_next()
    assert [c.args[0] for c in load.await_args_list] == ["61", "60"]
    assert (
        "Saved 2 character profiles"
        in (await authenticated_client.get(job + "?result=updated")).text
    )


async def test_profiles_reject_changed_selection_and_forged_scope(
    authenticated_client, profiles, sec_db, manager
):
    sid, cid, load = profiles
    client = authenticated_client
    token, _ = await proof(client, PROFILES + f"?series_id={sid}")
    assert (await client.get(PROFILES + f"?scope=library&series_id={sid}")).status_code == 422
    for form in ({"preview_token": "not-signed"}, {"preview_token": token, "scope": "library"}):
        assert (
            await client.post(PROFILES, data=form, headers=headers(client), follow_redirects=False)
        ).status_code in (409, 422)
    async with sec_db.begin() as db:
        (await db.get(LibraryCharacter, cid)).checked_at = datetime.now(UTC)
    assert (
        await client.post(
            PROFILES, data={"preview_token": token}, headers=headers(client), follow_redirects=False
        )
    ).status_code == 409
    async with sec_db() as db:
        assert await db.scalar(select(UtilityJob)) is None
    load.assert_not_awaited()


async def test_profile_run_rechecks_series_even_if_still_credited_elsewhere(
    authenticated_client, profiles, sec_db, manager
):
    sid, cid, load = profiles
    token, _ = await proof(authenticated_client, PROFILES + f"?series_id={sid}")
    job = await post(authenticated_client, PROFILES, preview_token=token)

    async def unlink(key):
        async with sec_db.begin() as db:
            await db.execute(
                delete(SeriesExternalIdentity).where(SeriesExternalIdentity.series_id == sid)
            )
        return answer(key)

    load.side_effect = unlink
    await manager.dispatch_next()
    assert load.await_count == 1
    assert "no longer" in (await authenticated_client.get(job)).text
    async with sec_db() as db:
        assert (await db.get(LibraryCharacter, cid)).checked_at is None


async def test_profiles_pause_resume_and_cancel(authenticated_client, profiles, sec_db, manager):
    sid, _, load = profiles
    client = authenticated_client
    token, _ = await proof(client, PROFILES + f"?series_id={sid}")
    path = await post(client, PROFILES, preview_token=token)

    async def pause(key):
        async with sec_db.begin() as db:
            await manager.pause_job(db, path.rsplit("/", 1)[1])
        return answer(key)

    load.side_effect = pause
    await manager.dispatch_next()
    assert load.await_count == 1 and "Resume" in (await client.get(path)).text
    load.side_effect = answer
    await post(client, path + "/resume")
    await manager.dispatch_next()
    assert len({c.args[0] for c in load.await_args_list}) == load.await_count == 2
    token, _ = await proof(client, PROFILES + "?scope=library")
    cancelled = await post(client, PROFILES, preview_token=token)
    await post(client, cancelled + "/cancel")
    await manager.dispatch_next()
    assert "Cancelled" in (await client.get(cancelled)).text and load.await_count == 2


@pytest.mark.parametrize("failure", ["auth", "rate", "settings"])
async def test_profiles_stop_before_sending_more_requests(
    authenticated_client, sec_db, profiles, manager, failure
):
    _, _, load = profiles
    token, _ = await proof(authenticated_client, PROFILES + "?scope=library")
    job = await post(authenticated_client, PROFILES, preview_token=token)
    if failure == "settings":
        async with sec_db.begin() as db:
            await db.execute(update(MetadataSourceConfig).values(revision=4))
    else:
        load.side_effect = MetadataSourceError(
            SourceStatus.AUTHENTICATION_FAILED if failure == "auth" else SourceStatus.RATE_LIMITED,
            60,
        )
    await manager.dispatch_next()
    assert load.await_count == (0 if failure == "settings" else 1)
    text = (await authenticated_client.get(job)).text
    assert {"auth": "credentials", "rate": "rate limit", "settings": "settings changed"}[
        failure
    ] in text
    async with sec_db() as db:
        assert (await db.scalar(select(UtilityJob.state))) == JobState.COMPLETED
        assert (
            await db.scalar(select(LibraryCharacter).where(LibraryCharacter.external_id == "60"))
        ).checked_at is None


async def test_missing_protocol_access_is_not_an_invitation_to_fetch(
    authenticated_client, unauthenticated_client, sec_api_key, sec_db, profiles, manager
):
    sid, _, load = profiles
    path = PROFILES + f"?series_id={sid}"
    token, _ = await proof(authenticated_client, path)
    forbidden = await unauthenticated_client.post(
        PROFILES,
        data={"preview_token": token},
        headers={"X-API-Key": sec_api_key},
        follow_redirects=False,
    )
    assert forbidden.status_code in (401, 403)
    async with sec_db.begin() as db:
        await db.execute(update(MetadataSourceConfig).values(enabled=False))
    disabled = await authenticated_client.get(path)
    assert "Metadata settings" in disabled.text and 'name="preview_token"' not in disabled.text
    assert (
        await authenticated_client.post(
            PROFILES,
            data={"preview_token": token},
            headers=headers(authenticated_client),
            follow_redirects=False,
        )
    ).status_code == 409
    load.assert_not_awaited()


async def test_cached_while_queued_profile_and_wrong_identity_are_not_overwritten(
    authenticated_client, profiles, sec_db, manager
):
    sid, cid, load = profiles
    token, _ = await proof(authenticated_client, PROFILES + f"?series_id={sid}")
    job = await post(authenticated_client, PROFILES, preview_token=token)
    async with sec_db.begin() as db:
        (await db.get(LibraryCharacter, cid)).checked_at = datetime.now(UTC)
    load.side_effect = lambda key: answer("90")
    await manager.dispatch_next()
    load.assert_awaited_once_with("61")
    body = (await authenticated_client.get(job)).text
    assert "Already cached" in body and "could not be verified" in body
    async with sec_db() as db:
        assert (await db.get(LibraryCharacter, cid)).name == "Lee"
        assert (
            await db.scalar(select(LibraryCharacter).where(LibraryCharacter.external_id == "61"))
        ).checked_at is None
