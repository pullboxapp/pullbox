"""Discover verified credits separately from editing the chosen issue list."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select, update

from pullbox.core.encryption import encrypt_secret
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import Issue, LibraryCharacter
from pullbox.models.issue import IssueAppearance
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.providers.metadata.metron import MetronSource
from pullbox.providers.metadata.metron_normalization import issue_detail
from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
from pullbox.services.character_registry import cast
from pullbox.services.metadata_discovery import MetadataSourceError
from tests.ui import test_enrichment_jobs
from tests.ui.test_character_enrichment import proof
from tests.ui.test_enrichment_jobs import forbid_online, headers, post, seed_cached_details
from tests.ui.test_utilities_enrichment import URL

pytest_plugins = ["conftest_security"]
sec_db = test_enrichment_jobs.sec_db
manager = test_enrichment_jobs.manager
PATH = URL + "/appearances"


def roster(key="101"):
    return issue_detail(
        dict(
            id=int(key),
            series={"id": 42},
            number="1",
            characters=[
                {"id": 43122, "name": "Superman (Earth Alpha)"},
                {"id": 100, "name": "Jor-El"},
            ],
        )
    )


async def setup(factory, source):
    sid, iid = await seed_cached_details(factory, source)
    async with factory.begin() as db:
        cached = await db.scalar(
            select(Entry).where(Entry.request["operation"].as_string() == "issue_details")
        )
        details = roster()
        cached.payload = {
            **cached.payload,
            "data": {
                **cached.payload["data"],
                "list_choices": details.list_choices,
                "resource_ids": details.resource_ids,
            },
        }
        db.add(IssueAppearance(issue_id=iid, kind="characters", position=0, name="Keep my cast"))
    return sid, iid


@pytest.mark.parametrize("source", [MetadataSource.METRON_API, MetadataSource.COMICVINE_API])
@pytest.mark.parametrize("library", [True, False])
async def test_offline_discovery_is_separate_from_the_selected_issue_list(
    authenticated_client, sec_db, manager, monkeypatch, source, library
):
    client = authenticated_client
    sid, iid = await setup(sec_db, source)
    forbid_online(monkeypatch)
    path = PATH + ("?scope=library" if library else f"?series_id={sid}")
    assert "Character appearances" in (await client.get(URL)).text
    token, message = await proof(client, path)
    assert "Estimated online lookups: 0" in message and "Gap Finder" in message
    async with sec_db() as db:
        assert not await cast(db, iid)
    job = await post(client, PATH, preview_token=token)
    assert job == await post(client, PATH, preview_token=token)
    await manager.dispatch_next()
    result = await client.get(job)
    assert "Character appearances" in result.text and "2 credits added" in result.text
    assert "Preview again" in result.text
    async with sec_db() as db:
        assert {c.external_id for c in await cast(db, iid)} == {"43122", "100"}
        assert list(await db.scalars(select(IssueAppearance.name))) == ["Keep my cast"]
        assert (await db.get(Issue, iid)).title == "Already set"
        assert not any(c.checked_at for c in await db.scalars(select(LibraryCharacter)))
    assert 'name="preview_token"' not in (await client.get(path)).text


@pytest.mark.parametrize("change", ["number", "settings", "link", "cache", "request"])
async def test_queued_discovery_never_switches_to_online_or_changed_target(
    authenticated_client, sec_db, manager, monkeypatch, change
):
    sid, iid = await setup(sec_db, MetadataSource.METRON_API)
    forbid_online(monkeypatch)
    token, _ = await proof(authenticated_client, PATH + f"?series_id={sid}")
    job = await post(authenticated_client, PATH, preview_token=token)
    async with sec_db.begin() as db:
        if change == "settings":
            await db.execute(update(MetadataSourceConfig).values(revision=4))
        elif change == "link":
            await db.execute(update(IssueExternalIdentity).values(revision=4))
        elif change == "number":
            (await db.get(Issue, iid)).issue_number = 9
        elif change == "request":
            await db.execute(update(Entry).values(request={}))
        else:
            await db.execute(delete(Entry))
    await manager.dispatch_next()
    async with sec_db() as db:
        assert not await db.scalar(select(LibraryCharacter))
    assert "Needs attention" in (await authenticated_client.get(job)).text


@pytest.mark.parametrize("failure", ["ok", "auth", "wrong", "relinked"])
async def test_online_is_explicit_and_revalidates_after_fetch(
    authenticated_client, sec_db, manager, monkeypatch, failure
):
    source = MetadataSource.METRON_API
    sid, iid = await setup(sec_db, source)
    async with sec_db.begin() as db:
        await db.execute(delete(Entry))
        await db.execute(
            update(MetadataSourceConfig).values(credential_secret=encrypt_secret("fixture-only"))
        )

    async def load(key, *, validator=None):
        if failure == "auth":
            raise MetadataSourceError(SourceStatus.AUTHENTICATION_FAILED)
        if failure == "relinked":
            async with sec_db.begin() as db:
                await db.execute(update(IssueExternalIdentity).values(revision=7))
        candidate = roster()
        if failure == "wrong":
            candidate.series_external_id = "999"
        return MetadataFetch(status=SourceStatus.OK, data=candidate)

    fetch = AsyncMock(side_effect=load)
    monkeypatch.setattr(MetronSource, "issue", fetch)
    client = authenticated_client
    path = PATH + f"?series_id={sid}"
    assert 'name="preview_token"' not in (await client.get(path)).text
    token, message = await proof(client, path + "&source=metron_api")
    assert "Estimated online lookups: 1" in message
    fetch.assert_not_awaited()
    assert (
        await client.post(
            PATH, data={"preview_token": token, "source": "comicvine_api"}, headers=headers(client)
        )
    ).status_code == 422
    job = await post(client, PATH, preview_token=token)
    await manager.dispatch_next()
    assert fetch.await_count == 1
    async with sec_db() as db:
        assert len(await cast(db, iid)) == (2 if failure == "ok" else 0)
    if failure == "auth":
        assert "credentials" in (await client.get(job)).text


async def test_discovery_holds_later_requests_on_access_failure(
    authenticated_client, sec_db, manager, monkeypatch
):
    sid, _ = await setup(sec_db, MetadataSource.METRON_API)
    async with sec_db.begin() as db:
        await db.execute(delete(Entry))
        await db.execute(
            update(MetadataSourceConfig).values(credential_secret=encrypt_secret("test-only"))
        )
        second = Issue(series_id=sid, issue_number=2)
        db.add(second)
        await db.flush()
        db.add(
            IssueExternalIdentity(
                issue_id=second.id,
                identity_namespace="metron",
                external_id="202",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
    fetch = AsyncMock(side_effect=MetadataSourceError(SourceStatus.AUTHENTICATION_FAILED))
    monkeypatch.setattr(MetronSource, "issue", fetch)
    token, message = await proof(authenticated_client, PATH + "?scope=library&source=metron_api")
    assert "Estimated online lookups: 2" in message
    job = await post(authenticated_client, PATH, preview_token=token)
    await manager.dispatch_next()
    fetch.assert_awaited_once()
    assert (await authenticated_client.get(job)).text.count("rejected the credentials") == 2


async def test_all_appearance_pages_are_bound_to_the_confirmation(
    authenticated_client, sec_db, manager, monkeypatch
):
    sid, _ = await setup(sec_db, MetadataSource.METRON_API)
    forbid_online(monkeypatch)
    async with sec_db.begin() as db:
        for number in range(2, 27):
            issue = Issue(series_id=sid, issue_number=number)
            db.add(issue)
            await db.flush()
            db.add(
                IssueExternalIdentity(
                    issue_id=issue.id,
                    identity_namespace="metron",
                    external_id=str(100 + number),
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
    client = authenticated_client
    path = PATH + f"?series_id={sid}&source=metron_api"
    token, first = await proof(client, path)
    assert "Includes all 2 pages" in first and "Estimated online lookups: 25" in first
    _, last = await proof(client, path + "&page=2")
    assert "#26" in last and "#26" not in first
    async with sec_db.begin() as db:
        await db.execute(
            delete(IssueExternalIdentity).where(IssueExternalIdentity.external_id == "126")
        )
    response = await client.post(PATH, data={"preview_token": token}, headers=headers(client))
    assert response.status_code == 409


async def test_unverified_cross_claim_cannot_override_a_verified_issue(sec_db):
    from pullbox.core.metadata_identity import (
        ExternalIdentityRef,
        IdentityNamespace,
        MetadataEntityKind,
    )
    from pullbox.services.metadata_enrichment import fill_linked_metadata

    sid, iid = await setup(sec_db, MetadataSource.METRON_API)
    async with sec_db.begin() as db:
        db.add(
            IssueExternalIdentity(
                issue_id=iid,
                identity_namespace="comicvine",
                external_id="300",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        await db.flush()
        detail = roster()
        detail.cross_identities = [
            ExternalIdentityRef(IdentityNamespace.COMICVINE, MetadataEntityKind.ISSUE, "301")
        ]
        await fill_linked_metadata(db, sid, None, {iid: detail})
        assert not await cast(db, iid)
